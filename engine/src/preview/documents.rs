use super::{photo, Handle, Owned, Pdfium, Release};
use anyhow::{ensure, Context, Result};
use std::{
    ffi::c_void,
    fs::{self, File},
    io::Write,
    path::{Path, PathBuf},
    ptr,
};

type Count = unsafe extern "system" fn(Handle) -> i32;
type Get = unsafe extern "system" fn(Handle) -> Handle;

#[repr(C)]
struct Writer {
    version: i32,
    write: unsafe extern "C" fn(*mut Writer, *const c_void, u32) -> i32,
    file: File,
}
unsafe extern "C" fn write_chunk(writer: *mut Writer, bytes: *const c_void, len: u32) -> i32 {
    if writer.is_null() || bytes.is_null() {
        return 0;
    }
    // PDFium supplies an immutable buffer for the duration of this callback.
    let data = std::slice::from_raw_parts(bytes.cast::<u8>(), len as usize);
    i32::from((*writer).file.write_all(data).is_ok())
}

impl Pdfium {
    // Document lifetime is scoped to the closure so the memory-backed input
    // cannot be released while PDFium is still reading it.
    fn with_doc<T>(&self, path: &Path, action: impl FnOnce(Handle, i32) -> Result<T>) -> Result<T> {
        let bytes = fs::read(path).with_context(|| {
            format!(
                "无法读取 {}",
                path.file_name().unwrap_or_default().to_string_lossy()
            )
        })?;
        unsafe {
            let close = *self.0.get::<Release>(b"FPDF_CloseDocument")?;
            type Open = unsafe extern "system" fn(*const u8, usize, *const i8) -> Handle;
            let raw = self.0.get::<Open>(b"FPDF_LoadMemDocument64")?(
                bytes.as_ptr(),
                bytes.len(),
                ptr::null(),
            );
            ensure!(!raw.is_null(), "无法读取 PDF，请检查文件是否加密或损坏");
            let doc = Owned(raw, close);
            ensure!(
                self.0.get::<Count>(b"FPDF_GetSecurityHandlerRevision")?(doc.0) < 0,
                "PDF 已加密，无法处理"
            );
            let count = self.0.get::<Count>(b"FPDF_GetPageCount")?(doc.0);
            ensure!(count > 0, "PDF 没有可用页面");
            action(doc.0, count)
        }
    }

    pub fn text(&self, path: &Path) -> Result<Vec<String>> {
        self.with_doc(path, |doc, count| unsafe {
            let close = *self.0.get::<Release>(b"FPDF_ClosePage")?;
            let release = *self.0.get::<Release>(b"FPDFText_ClosePage")?;
            let load = self
                .0
                .get::<unsafe extern "system" fn(Handle, i32) -> Handle>(b"FPDF_LoadPage")?;
            let text = self.0.get::<Get>(b"FPDFText_LoadPage")?;
            let length = self.0.get::<Count>(b"FPDFText_CountChars")?;
            type Read = unsafe extern "system" fn(Handle, i32, i32, *mut u16) -> i32;
            let read = self.0.get::<Read>(b"FPDFText_GetText")?;
            let mut pages = vec![];
            for index in 0..count {
                let raw = load(doc, index);
                ensure!(!raw.is_null(), "无法打开 PDF 页面");
                let page = Owned(raw, close);
                let raw = text(page.0);
                ensure!(!raw.is_null(), "无法读取 PDF 文本层");
                let layer = Owned(raw, release);
                let n = length(layer.0);
                ensure!((0..=4_000_000).contains(&n), "PDF 文本长度异常");
                let mut buf = vec![0; n as usize * 2 + 2];
                if n > 0 {
                    read(layer.0, 0, n, buf.as_mut_ptr());
                }
                let end = buf.iter().position(|c| *c == 0).unwrap_or(buf.len());
                pages.push(String::from_utf16_lossy(&buf[..end]));
            }
            Ok(pages)
        })
    }

    pub fn assemble(&self, files: &[PathBuf], output: &Path) -> Result<()> {
        // Import original pages as PDF objects, retaining selectable text.
        unsafe {
            let close = *self.0.get::<Release>(b"FPDF_CloseDocument")?;
            let raw = self
                .0
                .get::<unsafe extern "system" fn() -> Handle>(b"FPDF_CreateNewDocument")?(
            );
            ensure!(!raw.is_null(), "无法创建报销册");
            let dest = Owned(raw, close);
            type Import = unsafe extern "system" fn(Handle, Handle, *const i8, i32) -> i32;
            let import = self.0.get::<Import>(b"FPDF_ImportPages")?;
            let mut position = 0;
            for path in files {
                if path
                    .extension()
                    .is_some_and(|e| e.eq_ignore_ascii_case("pdf"))
                {
                    position += self.with_doc(path, |doc, count| {
                        ensure!(
                            import(dest.0, doc, ptr::null(), position) != 0,
                            "PDF 装订失败"
                        );
                        Ok(count)
                    })?;
                } else {
                    self.insert_photo(dest.0, position, path)?;
                    position += 1;
                }
            }
            let mut writer = Writer {
                version: 1,
                write: write_chunk,
                file: File::create_new(output)?,
            };
            type Save = unsafe extern "system" fn(Handle, *mut Writer, u32) -> i32;
            ensure!(
                self.0.get::<Save>(b"FPDF_SaveAsCopy")?(dest.0, &mut writer, 2) != 0,
                "报销册写入失败"
            );
            writer.file.sync_all()?;
            drop(writer);
            self.with_doc(output, |_, pages| {
                ensure!(position == pages, "报销册页数与原始材料不符");
                Ok(())
            })
        }
    }

    unsafe fn insert_photo(&self, doc: Handle, index: i32, path: &Path) -> Result<()> {
        let mut pixels = photo(path)?.to_rgb8();
        let (w, h) = (pixels.width() as i32, pixels.height() as i32);
        for rgb in pixels.as_mut().chunks_exact_mut(3) {
            rgb.swap(0, 2)
        }
        let close = *self.0.get::<Release>(b"FPDF_ClosePage")?;
        let destroy = *self.0.get::<Release>(b"FPDFBitmap_Destroy")?;
        type Page = unsafe extern "system" fn(Handle, i32, f64, f64) -> Handle;
        let raw = self.0.get::<Page>(b"FPDFPage_New")?(doc, index, 595., 842.);
        ensure!(!raw.is_null(), "无法创建付款凭证页");
        let page = Owned(raw, close);
        type Bitmap = unsafe extern "system" fn(i32, i32, i32, *mut u8, i32) -> Handle;
        let raw =
            self.0.get::<Bitmap>(b"FPDFBitmap_CreateEx")?(w, h, 2, pixels.as_mut_ptr(), w * 3);
        ensure!(!raw.is_null(), "付款凭证图片格式异常");
        let bitmap = Owned(raw, destroy);
        let release = *self.0.get::<Release>(b"FPDFPageObj_Destroy")?;
        let raw = self.0.get::<Get>(b"FPDFPageObj_NewImageObj")?(doc);
        ensure!(!raw.is_null(), "无法创建付款图片");
        let object = Owned(raw, release);
        type Set = unsafe extern "system" fn(*const Handle, i32, Handle, Handle) -> i32;
        ensure!(
            self.0.get::<Set>(b"FPDFImageObj_SetBitmap")?(ptr::null(), 0, object.0, bitmap.0) != 0,
            "图片写入失败"
        );
        let scale = (539. / w as f64).min(786. / h as f64);
        let (x, y) = (scale * w as f64, scale * h as f64);
        type Matrix = unsafe extern "system" fn(Handle, f64, f64, f64, f64, f64, f64) -> i32;
        ensure!(
            self.0.get::<Matrix>(b"FPDFImageObj_SetMatrix")?(
                object.0,
                x,
                0.,
                0.,
                y,
                (595. - x) / 2.,
                (842. - y) / 2.
            ) != 0,
            "图片定位失败"
        );
        type Insert = unsafe extern "system" fn(Handle, Handle) -> i32;
        ensure!(
            self.0.get::<Insert>(b"FPDFPage_InsertObject")?(page.0, object.0) != 0,
            "图片插入失败"
        );
        std::mem::forget(object); // ownership transferred to the page
        ensure!(
            self.0.get::<Count>(b"FPDFPage_GenerateContent")?(page.0) != 0,
            "付款页面生成失败"
        );
        Ok(())
    }
}
