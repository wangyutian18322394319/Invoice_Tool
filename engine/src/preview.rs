use crate::string;
use image::ImageDecoder;
mod documents;
use anyhow::{ensure, Context, Result};
use base64::{engine::general_purpose::STANDARD, Engine as _};
use libloading::Library;
use serde_json::{json, Value as V};
use std::{
    env,
    ffi::c_void,
    fs,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::Arc,
    time::SystemTime,
};

type Handle = *mut c_void;
type Release = unsafe extern "system" fn(Handle);
struct Owned(Handle, Release);
impl Drop for Owned {
    fn drop(&mut self) {
        // SAFETY: created only after a successful PDFium call with its matching destructor.
        unsafe { (self.1)(self.0) }
    }
}
pub struct Pdfium(Library, unsafe extern "system" fn());
impl Drop for Pdfium {
    fn drop(&mut self) {
        unsafe { (self.1)() }
    }
}
impl Pdfium {
    fn load() -> Result<Self> {
        let exe = env::current_exe()?;
        let mut path = exe.with_file_name("pdfium.dll");
        if !path.exists() {
            path = exe
                .with_file_name("_internal")
                .join("pypdfium2_raw/pdfium.dll")
        }
        if !path.exists() {
            if let Some(root) = exe
                .ancestors()
                .find(|p| p.join("desktop_worker.py").is_file())
            {
                path = root
                    .join("dist_native_engine/invoice-engine/_internal/pypdfium2_raw/pdfium.dll");
            }
        }
        // SAFETY: load only the packaged PDFium library by absolute path. The
        // process has one instance, used exclusively on the request thread.
        unsafe {
            let lib = Library::new(path)?;
            let init = *lib.get::<unsafe extern "system" fn()>(b"FPDF_InitLibrary")?;
            let destroy = *lib.get::<unsafe extern "system" fn()>(b"FPDF_DestroyLibrary")?;
            init();
            Ok(Self(lib, destroy))
        }
    }

    pub fn render(&self, path: &Path, number: u32, limit: f64) -> Result<Image> {
        let bytes = fs::read(path)?;
        let (mut pixels, width, height, pages);
        // SAFETY: signatures match the bundled pypdfium2_raw bindings. The PDF
        // byte buffer outlives the document, and pixels outlive the bitmap.
        // RAII drops bitmap, page and document in reverse order on all exits.
        unsafe {
            let load = self
                .0
                .get::<unsafe extern "system" fn(*const u8, usize, *const i8) -> Handle>(
                    b"FPDF_LoadMemDocument64",
                )?;
            let close = *self.0.get::<Release>(b"FPDF_CloseDocument")?;
            let raw = load(bytes.as_ptr(), bytes.len(), std::ptr::null());
            ensure!(!raw.is_null(), "无法读取 PDF，请检查文件或密码");
            let doc = Owned(raw, close);
            pages = self
                .0
                .get::<unsafe extern "system" fn(Handle) -> i32>(b"FPDF_GetPageCount")?(
                doc.0
            );
            ensure!(pages > 0 && number < pages as u32, "PDF 页码超出范围");
            let close = *self.0.get::<Release>(b"FPDF_ClosePage")?;
            let raw = self
                .0
                .get::<unsafe extern "system" fn(Handle, i32) -> Handle>(b"FPDF_LoadPage")?(
                doc.0,
                number as i32,
            );
            ensure!(!raw.is_null(), "PDF 页面加载失败");
            let page = Owned(raw, close);
            type Size = unsafe extern "system" fn(Handle) -> f32;
            let w = self.0.get::<Size>(b"FPDF_GetPageWidthF")?(page.0) as f64;
            let h = self.0.get::<Size>(b"FPDF_GetPageHeightF")?(page.0) as f64;
            let scale = (limit / w.max(h)).min(3.0);
            width = (w * scale).ceil() as i32;
            height = (h * scale).ceil() as i32;
            ensure!(
                (1..=2801).contains(&width) && (1..=2801).contains(&height),
                "PDF 页面尺寸异常"
            );
            pixels = vec![255u8; (width * height * 3) as usize];
            type Create = unsafe extern "system" fn(i32, i32, i32, *mut u8, i32) -> Handle;
            let destroy = *self.0.get::<Release>(b"FPDFBitmap_Destroy")?;
            let raw = self.0.get::<Create>(b"FPDFBitmap_CreateEx")?(
                width,
                height,
                2,
                pixels.as_mut_ptr(),
                width * 3,
            );
            ensure!(!raw.is_null(), "PDF 位图创建失败");
            let bitmap = Owned(raw, destroy);
            type Render = unsafe extern "system" fn(Handle, Handle, i32, i32, i32, i32, i32, i32);
            // FPDF_ANNOT | FPDF_REVERSE_BYTE_ORDER, producing packed RGB.
            self.0.get::<Render>(b"FPDF_RenderPageBitmap")?(
                bitmap.0,
                page.0,
                0,
                0,
                width,
                height,
                0,
                1 | 16,
            );
        }
        let mut data = Vec::new();
        let mut encoder = png::Encoder::new(&mut data, width as u32, height as u32);
        encoder.set_color(png::ColorType::Rgb);
        encoder.set_compression(png::Compression::Fast);
        let mut writer = encoder.write_header()?;
        writer.write_image_data(&pixels)?;
        writer.finish()?;
        Ok(Image {
            data: data.into(),
            pages: pages as u32,
        })
    }
}

#[derive(Clone)]
pub struct Image {
    pub data: Arc<[u8]>,
    pub pages: u32,
}
impl Image {
    pub fn json(&self) -> V {
        json!({"data":STANDARD.encode(&self.data),"pages":self.pages})
    }
}

// Only image_binary uses this frame. Zero pages signals a UTF-8 error string.
pub fn send_frame(result: Result<Image>) -> Result<()> {
    let (pages, data) = match result {
        Ok(img) => (img.pages, img.data),
        Err(e) => (0, format!("{e:#}").into_bytes().into()),
    };
    let mut out = io::stdout().lock();
    out.write_all(&pages.to_le_bytes())?;
    out.write_all(&u32::try_from(data.len())?.to_le_bytes())?;
    out.write_all(&data)?;
    out.flush()?;
    Ok(())
}

type Key = (PathBuf, u32, SystemTime, u64);
#[derive(Default)]
pub struct Preview {
    pdf: Option<Pdfium>,
    cache: Vec<(Key, Image)>,
}
impl Preview {
    pub fn library(&mut self) -> Result<&Pdfium> {
        if self.pdf.is_none() {
            self.pdf = Some(Pdfium::load().context("缺少 PDFium 组件，请从完整目录运行")?)
        }
        Ok(self.pdf.as_ref().unwrap())
    }
    pub fn raster(path: &Path, limit: u32) -> Result<Image> {
        let image = photo(path)?;
        let mut out = io::Cursor::new(Vec::new());
        let image = if image.width().max(image.height()) > limit {
            image.resize(limit, limit, image::imageops::FilterType::Lanczos3)
        } else {
            image
        };
        image.write_to(&mut out, image::ImageFormat::Png)?;
        Ok(Image {
            data: out.into_inner().into(),
            pages: 1,
        })
    }
    pub fn get(&mut self, q: &V) -> Result<Image> {
        let path = PathBuf::from(string(&q["path"]));
        let info = fs::metadata(&path)?;
        let page = u32::try_from(q["page"].as_u64().context("页码无效")?)?;
        let key = (path.clone(), page, info.modified()?, info.len());
        if let Some(pos) = self.cache.iter().position(|(k, _)| *k == key) {
            let entry = self.cache.remove(pos);
            let image = entry.1.clone();
            self.cache.push(entry);
            return Ok(image);
        }
        let is_pdf = path
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("pdf"));
        let image = if is_pdf {
            self.library()?.render(&path, page, 2800.)?
        } else {
            Self::raster(&path, 2800)?
        };
        const LIMIT: usize = 32 * 1024 * 1024;
        if image.data.len() <= LIMIT {
            while self.cache.len() >= 8
                || image.data.len() + self.cache.iter().map(|(_, v)| v.data.len()).sum::<usize>()
                    > LIMIT
            {
                self.cache.remove(0);
            }
            self.cache.push((key, image.clone()));
        }
        Ok(image)
    }
}
fn photo(path: &Path) -> Result<image::DynamicImage> {
    let mut decoder = image::ImageReader::open(path)?
        .with_guessed_format()?
        .into_decoder()?;
    let (w, h) = decoder.dimensions();
    ensure!(
        w > 0 && h > 0 && u64::from(w) * u64::from(h) <= 60_000_000,
        "图片尺寸异常或过大"
    );
    let rotation = decoder.orientation()?;
    let mut image = image::DynamicImage::from_decoder(decoder)?;
    image.apply_orientation(rotation);
    Ok(image)
}
