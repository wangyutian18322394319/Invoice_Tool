use crate::{preview::Image, store::atomic, string};
use anyhow::{bail, ensure, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde_json::{json, Value as V};
use std::{
    env, fs,
    path::PathBuf,
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    time::Duration,
};

fn protect(bytes: &[u8], decrypt: bool) -> Result<Vec<u8>> {
    use std::ptr::{null, null_mut};
    use windows_sys::Win32::{
        Foundation::LocalFree,
        Security::Cryptography::{CryptProtectData, CryptUnprotectData, CRYPT_INTEGER_BLOB},
    };
    let input = CRYPT_INTEGER_BLOB {
        cbData: bytes.len().try_into()?,
        pbData: bytes.as_ptr().cast_mut(),
    };
    let mut out = CRYPT_INTEGER_BLOB {
        cbData: 0,
        pbData: null_mut(),
    };
    // DPAPI allocates the returned blob. Copy before releasing it with LocalFree.
    unsafe {
        let ok = if decrypt {
            CryptUnprotectData(&input, null_mut(), null(), null(), null(), 1, &mut out)
        } else {
            CryptProtectData(&input, null(), null(), null(), null(), 1, &mut out)
        };
        ensure!(
            ok != 0 && !out.pbData.is_null(),
            "无法使用当前 Windows 账户处理密钥"
        );
        let result = std::slice::from_raw_parts(out.pbData, out.cbData as usize).to_vec();
        LocalFree(out.pbData.cast());
        Ok(result)
    }
}
fn endpoint(base: &str) -> Result<String> {
    let base = base.trim().trim_end_matches('/');
    let url = url::Url::parse(base).map_err(|_| anyhow::anyhow!("API 地址无效"))?;
    ensure!(
        url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none()
            && url.host().is_some(),
        "API 地址不能包含账号、密码、查询参数或片段"
    );
    ensure!(
        url.scheme() == "https"
            || (url.scheme() == "http"
                && matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"))),
        "API 地址必须使用 HTTPS，本机测试地址除外"
    );
    Ok(if base.ends_with("/chat/completions") {
        base.into()
    } else {
        format!("{base}/chat/completions")
    })
}

#[derive(Default)]
pub struct Settings {
    public: V,
    key: String,
}
impl Settings {
    fn path() -> Result<PathBuf> {
        Ok(
            PathBuf::from(env::var_os("LOCALAPPDATA").context("缺少本地应用数据目录")?)
                .join("InvoiceOrganizer/settings.json"),
        )
    }
    pub fn settings(&mut self, values: Option<&V>) -> Result<V> {
        let path = Self::path()?;
        if self.public.is_null() {
            let mut config = json!({"base_url":"https://api.deepseek.com","model":"deepseek-flash","remember":false,"json_mode":true});
            if path.is_file() {
                let stored: V = serde_json::from_slice(&fs::read(&path)?)?;
                for (k, v) in config.as_object_mut().unwrap() {
                    if let Some(value) = stored.get(k) {
                        *v = value.clone()
                    }
                }
                if let Some(key) = stored["protected_key"].as_str() {
                    self.key = STANDARD
                        .decode(key)
                        .ok()
                        .and_then(|v| protect(&v, true).ok())
                        .and_then(|v| String::from_utf8(v).ok())
                        .unwrap_or_default()
                }
            }
            self.public = config;
        }
        if let Some(values) = values {
            let mut next = self.public.clone();
            for (k, v) in next.as_object_mut().unwrap() {
                if let Some(value) = values.get(k) {
                    *v = value.clone()
                }
            }
            let url = endpoint(string(&next["base_url"]))?;
            let supplied = string(&values["api_key"]).trim();
            let key = if supplied.is_empty() {
                ensure!(
                    self.key.is_empty()
                        || endpoint(string(&self.public["base_url"])).ok().as_ref() == Some(&url),
                    "更换 API 地址时请重新填写对应密钥"
                );
                &self.key
            } else {
                supplied
            };
            let mut disk = next.clone();
            if next["remember"] == true && !key.is_empty() {
                disk["protected_key"] = json!(STANDARD.encode(protect(key.as_bytes(), false)?))
            }
            fs::create_dir_all(path.parent().unwrap())?;
            atomic(&path, &serde_json::to_vec_pretty(&disk)?, false)?;
            self.key = key.into();
            self.public = next;
        }
        Ok(self.public.clone())
    }

    pub fn call(&self, image: &Image, prompt: &str, cancel: &AtomicBool) -> Result<V> {
        ensure!(
            !self.key.is_empty() && !string(&self.public["model"]).trim().is_empty(),
            "请先在识别设置中填写密钥和支持图像输入的模型"
        );
        let url = endpoint(string(&self.public["base_url"]))?;
        let mut payload = json!({"model":self.public["model"],"stream":false,"temperature":0,"max_tokens":16000,
            "messages":[{"role":"user","content":[{"type":"text","text":prompt},{"type":"image_url","image_url":{"url":format!("data:image/png;base64,{}",STANDARD.encode(&image.data)),"detail":"high"}}]}]});
        if self.public["json_mode"] == true {
            payload["response_format"] = json!({"type":"json_object"})
        }
        ensure!(!cancel.load(Ordering::SeqCst), "任务已停止");
        let auth = format!("Bearer {}", self.key);
        let (tx, rx) = mpsc::sync_channel(1);
        std::thread::spawn(move || {
            let _ = tx.send(request(url, auth, payload));
        });
        loop {
            ensure!(!cancel.load(Ordering::SeqCst), "任务已停止");
            match rx.recv_timeout(Duration::from_millis(100)) {
                Ok(r) => return r,
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(_) => bail!("识别请求意外中断"),
            }
        }
    }
}

fn request(url: String, auth: String, payload: V) -> Result<V> {
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_connect(Some(Duration::from_secs(15)))
        .timeout_global(Some(Duration::from_secs(180)))
        .max_redirects(0)
        .http_status_as_error(false)
        .build()
        .into();
    let mut response = agent
        .post(url)
        .header("Authorization", auth)
        .send_json(payload)
        .map_err(|_| anyhow::anyhow!("API 连接失败，请检查地址、网络或请求超时"))?;
    match response.status().as_u16() {
        200 => (),
        401 => bail!("API 密钥无效"),
        402 => bail!("API 余额不足"),
        403 => bail!("API 无访问权限"),
        404 => bail!("API 地址或模型不存在"),
        429 => bail!("API 请求限流，请稍后重试"),
        400 => bail!("请求不兼容，请确认模型支持 image_url 图像输入及 JSON 模式"),
        code => bail!("API 请求失败，HTTP {code}"),
    }
    let data: V = response
        .body_mut()
        .read_json()
        .map_err(|_| anyhow::anyhow!("API 返回格式错误"))?;
    let choice = &data["choices"][0];
    ensure!(
        choice["finish_reason"] == "stop",
        "模型输出未完整结束，本次结果不写入"
    );
    let mut content = choice["message"]["content"]
        .as_str()
        .context("API 没有返回文本 JSON")?
        .trim();
    if content.starts_with("```") && content.ends_with("```") {
        content = content
            .split_once('\n')
            .context("模型未返回有效 JSON")?
            .1
            .trim_end_matches("```")
            .trim()
    }
    let result: V = serde_json::from_str(content)
        .map_err(|_| anyhow::anyhow!("模型未返回有效 JSON，识别结果未写入"))?;
    ensure!(result.is_object(), "识别结果必须是 JSON 对象");
    Ok(result)
}
