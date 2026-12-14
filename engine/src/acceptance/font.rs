use anyhow::{ensure, Context, Result};
use pdf_writer::{
    types::{CidFontType, FontFlags, SystemInfo, UnicodeCmap},
    Finish, Name, Pdf, Rect, Ref, Str,
};
use std::{collections::HashMap, fs, path::PathBuf};
use subsetter::GlyphRemapper;
use ttf_parser::{Face, GlyphId};

pub(super) fn load(files: &[&str]) -> Result<Vec<u8>> {
    let fonts =
        PathBuf::from(std::env::var_os("WINDIR").context("未找到 Windows 字体目录")?).join("Fonts");
    files
        .iter()
        .find_map(|f| fs::read(fonts.join(f)).ok())
        .context("未找到中文字体，请在 Windows 中安装简体中文字体")
}

// Each distinct Unicode character gets its own CID, even if the font maps
// multiple code points to one glyph. This keeps copied PDF text lossless.
pub(super) struct Font<'a> {
    face: Face<'a>,
    data: &'a [u8],
    chars: HashMap<char, u16>,
    glyphs: Vec<(char, GlyphId)>,
    pub key: Name<'static>,
    pub id: Ref,
}

impl<'a> Font<'a> {
    pub fn new(data: &'a [u8], key: Name<'static>, id: i32) -> Result<Self> {
        let face = Face::parse(data, 0).map_err(|_| anyhow::anyhow!("无法读取中文字体"))?;
        Ok(Self {
            face,
            data,
            chars: HashMap::new(),
            glyphs: Vec::new(),
            key,
            id: Ref::new(id),
        })
    }

    fn width(&self, glyph: GlyphId) -> f32 {
        self.face
            .glyph_hor_advance(glyph)
            .unwrap_or(self.face.units_per_em()) as f32
            / self.face.units_per_em() as f32
    }

    pub fn wrap(&self, text: &str, size: f32, width: f32) -> Vec<String> {
        let mut lines = vec![];
        let mut line = String::new();
        let mut used = 0.0;
        for ch in text
            .replace("\r\n", "\n")
            .replace('\r', "\n")
            .replace('\t', "    ")
            .chars()
        {
            let advance = self
                .face
                .glyph_index(ch)
                .map_or(size, |g| size * self.width(g));
            if ch == '\n' || (used + advance > width && !line.is_empty()) {
                lines.push(std::mem::take(&mut line));
                used = 0.0;
                if ch == '\n' {
                    continue;
                }
            }
            line.push(ch);
            used += advance;
        }
        lines.push(line);
        lines
    }

    pub fn encode(&mut self, text: &str) -> Result<(Vec<u8>, f32)> {
        let mut bytes = Vec::with_capacity(text.len());
        let mut width = 0.0;
        for ch in text.chars() {
            let cid = if let Some(&cid) = self.chars.get(&ch) {
                cid
            } else {
                let glyph = self.face.glyph_index(ch).with_context(|| {
                    format!("当前字体不支持字符 {ch} (U+{:04X})，请检查明细", ch as u32)
                })?;
                ensure!(self.glyphs.len() < 65534, "验收单字符种类过多");
                self.glyphs.push((ch, glyph));
                let cid = self.glyphs.len() as u16;
                self.chars.insert(ch, cid);
                cid
            };
            bytes.extend(cid.to_be_bytes());
            width += self.width(self.glyphs[cid as usize - 1].1);
        }
        Ok((bytes, width))
    }

    // The caller reserves six object IDs for each embedded TrueType subset.
    pub fn embed(self, pdf: &mut Pdf, base: Name) -> Result<()> {
        let [cid, descriptor, file, unicode, map] =
            [1, 2, 3, 4, 5].map(|n| Ref::new(self.id.get() + n));
        let info = SystemInfo {
            registry: Str(b"Adobe"),
            ordering: Str(b"Identity"),
            supplement: 0,
        };
        let mut mapper = GlyphRemapper::new();
        let mut lookup = vec![0u8, 0];
        let mut cmap = UnicodeCmap::<u16>::new(
            Name(b"InvoiceUnicode"),
            SystemInfo {
                ordering: Str(b"UCS"),
                ..info
            },
        );
        for (i, &(ch, gid)) in self.glyphs.iter().enumerate() {
            lookup.extend(mapper.remap(gid.0).to_be_bytes());
            cmap.pair(i as u16 + 1, ch);
        }
        let font = subsetter::subset(self.data, 0, &mapper).context("无法嵌入 PDF 中文字体")?;
        pdf.stream(file, &font)
            .pair(Name(b"Length1"), font.len() as i32);
        pdf.stream(map, &lookup);
        pdf.stream(unicode, &cmap.finish());
        pdf.type0_font(self.id)
            .base_font(base)
            .encoding_predefined(Name(b"Identity-H"))
            .descendant_font(cid)
            .to_unicode(unicode);
        let mut child = pdf.cid_font(cid);
        child
            .subtype(CidFontType::Type2)
            .base_font(base)
            .system_info(info)
            .font_descriptor(descriptor)
            .cid_to_gid_map_stream(map);
        child
            .widths()
            .consecutive(1, self.glyphs.iter().map(|(_, g)| self.width(*g) * 1000.0));
        child.finish();
        let b = self.face.global_bounding_box();
        let units = |v: i16| v as f32 * 1000.0 / self.face.units_per_em() as f32;
        pdf.font_descriptor(descriptor)
            .name(base)
            .flags(FontFlags::SYMBOLIC)
            .bbox(Rect::new(
                units(b.x_min),
                units(b.y_min),
                units(b.x_max),
                units(b.y_max),
            ))
            .ascent(units(self.face.ascender()))
            .descent(units(self.face.descender()))
            .cap_height(units(
                self.face.capital_height().unwrap_or(self.face.ascender()),
            ))
            .italic_angle(0.0)
            .stem_v(80.0)
            .font_file2(file);
        Ok(())
    }
}
