"""File conversions used by the /convert page.

Each function reads input files from a private working directory and returns
the path of the result inside that directory. Failures the user can fix are
raised as ConversionError with a readable message.
"""

import shutil
import subprocess
import zipfile
from pathlib import Path


class ConversionError(Exception):
    pass


WORD_EXTENSIONS = {".doc", ".docx", ".odt", ".rtf"}
PDF_EXTENSIONS = {".pdf"}
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".heif",
}

MAX_IMAGES = 100
MAX_PDF_PAGES = 300
MAX_MERGE_FILES = 50
MAX_MERGE_PAGES = 2000
PAGE_SIZES_MM = {"a4": (210, 297), "letter": (215.9, 279.4)}


def word_to_pdf(source, workdir):
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise ConversionError(
            "Word to PDF needs LibreOffice, which is not installed on this server. "
            "Run the app with Docker to use it."
        )
    out_dir = workdir / "out"
    # A private profile per conversion lets several conversions run at once.
    profile = (workdir / "lo-profile").as_uri()
    try:
        subprocess.run(
            [
                soffice,
                f"-env:UserInstallation={profile}",
                "--headless",
                "--norestore",
                "--convert-to",
                "pdf",
                "--outdir",
                str(out_dir),
                str(source),
            ],
            check=True,
            capture_output=True,
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        raise ConversionError("The document took too long to convert.")
    except subprocess.CalledProcessError:
        raise ConversionError("LibreOffice could not convert this document.")
    result = out_dir / f"{source.stem}.pdf"
    if not result.exists():
        raise ConversionError("LibreOffice could not convert this document.")
    return result


def open_pdf(source):
    import pymupdf

    try:
        document = pymupdf.open(source)
    except Exception:
        raise ConversionError("This file is not a readable PDF.")
    if document.needs_pass:
        document.close()
        raise ConversionError("Password-protected PDFs are not supported.")
    if document.page_count == 0:
        document.close()
        raise ConversionError("This PDF has no pages.")
    return document


def images_to_pdf(sources, workdir, page_size="a4"):
    import img2pdf
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
    except ImportError:
        pass

    if len(sources) > MAX_IMAGES:
        raise ConversionError(f"Choose at most {MAX_IMAGES} images at a time.")

    # img2pdf embeds JPEG and PNG without re-encoding; other formats, transparency,
    # and rotated phone photos are normalised with Pillow first.
    prepared = []
    for index, source in enumerate(sources):
        try:
            with Image.open(source) as image:
                image_format = image.format
                rotated = image.getexif().get(0x0112, 1) not in (1, None)
                has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
                if image_format in ("JPEG", "PNG") and not rotated and not has_alpha and image.mode != "P":
                    prepared.append(str(source))
                    continue
                image = ImageOps.exif_transpose(image)
                if image.mode in ("RGBA", "LA", "PA", "P"):
                    image = image.convert("RGBA")
                    background = Image.new("RGB", image.size, "white")
                    background.paste(image, mask=image.getchannel("A"))
                    image = background
                elif image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                target = workdir / f"prepared-{index:03d}.png"
                image.save(target, "PNG")
                prepared.append(str(target))
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError):
            raise ConversionError(f"“{source.name}” is not a supported image.")

    if page_size in PAGE_SIZES_MM:
        width, height = PAGE_SIZES_MM[page_size]
        layout = img2pdf.get_layout_fun(
            (img2pdf.mm_to_pt(width), img2pdf.mm_to_pt(height)),
            fit=img2pdf.FitMode.into,
            auto_orient=True,
        )
    else:
        layout = None

    result = workdir / "images.pdf"
    try:
        result.write_bytes(img2pdf.convert(prepared, layout_fun=layout))
    except Exception:
        raise ConversionError("Could not combine these images into a PDF.")
    return result


def pdf_to_images(source, workdir, image_format="png", dpi=150, name=None):
    stem = name or source.stem
    document = open_pdf(source)
    try:
        if document.page_count > MAX_PDF_PAGES:
            raise ConversionError(f"PDFs with more than {MAX_PDF_PAGES} pages are not supported.")
        extension = "jpg" if image_format == "jpg" else "png"
        out_dir = workdir / "pages"
        out_dir.mkdir()
        pages = []
        digits = max(3, len(str(document.page_count)))
        for number, page in enumerate(document, start=1):
            pixmap = page.get_pixmap(dpi=dpi, alpha=False)
            target = out_dir / f"{stem}-page-{number:0{digits}d}.{extension}"
            if extension == "jpg":
                pixmap.save(target, jpg_quality=90)
            else:
                pixmap.save(target)
            pages.append(target)
    finally:
        document.close()

    if len(pages) == 1:
        return pages[0]
    result = workdir / f"{stem}-images.zip"
    with zipfile.ZipFile(result, "w", zipfile.ZIP_STORED) as archive:
        for page in pages:
            archive.write(page, page.name)
    return result


def merge_pdfs(sources, workdir, names=None):
    """Join PDFs in the given order, with a bookmark at the start of each file."""
    import pymupdf

    names = names or [source.stem for source in sources]
    if len(sources) < 2:
        raise ConversionError("Choose at least two PDFs to merge.")
    if len(sources) > MAX_MERGE_FILES:
        raise ConversionError(f"Choose at most {MAX_MERGE_FILES} PDFs at a time.")

    merged = pymupdf.open()
    try:
        bookmarks = []
        for source, name in zip(sources, names):
            try:
                document = open_pdf(source)
            except ConversionError as error:
                raise ConversionError(f"“{name}”: {error}")
            try:
                if merged.page_count + document.page_count > MAX_MERGE_PAGES:
                    raise ConversionError(f"The merged PDF would have more than {MAX_MERGE_PAGES} pages.")
                bookmarks.append([1, name, merged.page_count + 1])
                merged.insert_pdf(document)
            finally:
                document.close()
        merged.set_toc(bookmarks)
        result = workdir / "merged.pdf"
        try:
            merged.save(result, garbage=3, deflate=True)
        except Exception:
            raise ConversionError("Could not save the merged PDF.")
    finally:
        merged.close()
    return result


JOB_SHEET_CSS = (
    "body { font-family: sans-serif; font-size: 11pt; line-height: 1.4; color: #1d1d1f; }"
    " h1 { font-size: 18pt; margin: 0 0 12pt; }"
    " h2 { font-size: 12pt; margin: 14pt 0 4pt; }"
    " table { border-collapse: collapse; width: 100%; }"
    " th, td { border: 1px solid #c7c7cc; padding: 4pt 6pt; text-align: left; vertical-align: top; }"
    " th { background-color: #f2f2f7; }"
    " p { margin: 0; }"
)


def _job_sheet_body(title, rows, sections, image=None, image_src=None):
    """The job sheet's HTML parts; the picture, if any, is shown with image_src."""
    import html

    def text(value):
        return "<br>".join(html.escape(line) for line in str(value).split("\n"))

    body = [f"<h1>{text(title)}</h1>", "<table>"]
    # MuPDF ignores a percentage width on th and lets the label column collapse under the
    # values (request #41), so the column gets a fixed width in points.
    body += [f'<tr><th width="140">{text(label)}</th><td>{text(value)}</td></tr>' for label, value in rows]
    body.append("</table>")
    for heading, value in sections:
        if value:
            body.append(f"<h2>{text(heading)}</h2><p>{text(value)}</p>")
    if image is not None:
        from PIL import Image

        with Image.open(image) as picture:
            width, height = picture.size
        # Fit inside 300 x 360 points so a tall photo never overflows the page.
        scale = min(300 / width, 360 / height)
        body.append(f'<h2>Picture</h2><p><img src="{html.escape(image_src)}" '
                    f'width="{width * scale:.0f}" height="{height * scale:.0f}"></p>')
    return body


# Request #55: the Google Doc is a compact IT support report: small fonts, a header line, the details in
# a two-pair table, then the text, the picture and lines to sign. Google Docs keeps inline styles more
# reliably than a <style> block, so each element carries its own.
REPORT_FONT = "font-family: Arial, 'Sarabun', sans-serif; color: #1d1d1f;"
REPORT_CELL = "border: 1px solid #c7c7cc; padding: 3pt 5pt; vertical-align: top; font-size: 9pt;"


def job_sheet_html(title, rows, sections, image=None, heading="IT SUPPORT · JOB REPORT", footer=""):
    """The job sheet as one HTML page, its picture built in, for Google Docs to turn into a document."""
    import base64
    import html
    import mimetypes

    def text(value):
        return "<br>".join(html.escape(line) for line in str(value).split("\n"))

    body = [
        f'<p style="{REPORT_FONT} font-size: 8pt; color: #6e6e73; letter-spacing: 1pt; margin: 0;">'
        f"<b>{text(heading)}</b></p>",
        f'<h1 style="{REPORT_FONT} font-size: 14pt; margin: 2pt 0 6pt;">{text(title)}</h1>',
        f'<table style="border-collapse: collapse; width: 100%; {REPORT_FONT}">',
    ]
    # Two label/value pairs a line keep the details to a few lines; a long value gets a line of its own.
    pairs = list(rows)
    index = 0
    while index < len(pairs):
        label, value = pairs[index]
        cells = [(label, value)]
        if len(str(value)) <= 40 and index + 1 < len(pairs) and len(str(pairs[index + 1][1])) <= 40:
            cells.append(pairs[index + 1])
        index += len(cells)
        span = "" if len(cells) == 2 else ' colspan="3"'
        line = "".join(
            f'<td style="{REPORT_CELL} background-color: #f2f2f7; width: 18%;"><b>{text(name)}</b></td>'
            f'<td style="{REPORT_CELL}"{span}>{text(item)}</td>'
            for name, item in cells
        )
        body.append(f"<tr>{line}</tr>")
    body.append("</table>")

    def section(name):
        return (f'<h2 style="{REPORT_FONT} font-size: 10pt; margin: 10pt 0 3pt; padding-bottom: 2pt;'
                f' border-bottom: 1px solid #c7c7cc;">{text(name)}</h2>')

    for name, value in sections:
        if value:
            body.append(section(name)
                        + f'<p style="{REPORT_FONT} font-size: 9pt; line-height: 1.35; margin: 0;">{text(value)}</p>')
    if image is not None:
        from PIL import Image

        kind = mimetypes.guess_type(str(image))[0] or "image/jpeg"
        source = f"data:{kind};base64," + base64.b64encode(Path(image).read_bytes()).decode("ascii")
        with Image.open(image) as picture:
            width, height = picture.size
        scale = min(240 / width, 280 / height, 1)  # Small enough to leave room for the rest of the page.
        body.append(section("Picture") + f'<p style="margin: 0;"><img src="{source}" '
                    f'width="{width * scale:.0f}" height="{height * scale:.0f}"></p>')
    signature = (f'<td style="{REPORT_CELL} width: 50%; height: 42pt;">{{}}<br><br><br>'
                 '<span style="color: #6e6e73; font-size: 8pt;">Signature · Date</span></td>')
    body.append(section("Sign-off")
                + f'<table style="border-collapse: collapse; width: 100%; {REPORT_FONT}"><tr>'
                + signature.format("<b>Asked by</b>") + signature.format("<b>IT staff</b>") + "</tr></table>")
    if footer:
        body.append(f'<p style="{REPORT_FONT} font-size: 7pt; color: #8e8e93; margin: 8pt 0 0;">{text(footer)}</p>')
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title></head>'
            f'<body style="{REPORT_FONT} font-size: 9pt;">{"".join(body)}</body></html>')


def job_sheet_pdf(title, rows, sections, image=None):
    """An A4 sheet: a title, a table of label/value rows, text sections and a picture; the PDF's bytes."""
    import io

    import pymupdf

    body = _job_sheet_body(title, rows, sections, image, Path(image).name if image is not None else None)
    archive = pymupdf.Archive(str(Path(image).parent)) if image is not None else None
    css = JOB_SHEET_CSS
    output = io.BytesIO()
    try:
        story = pymupdf.Story(html="".join(body), user_css=css, archive=archive)
        writer = pymupdf.DocumentWriter(output)
        page = pymupdf.paper_rect("a4")
        frame = page + (50, 50, -50, -50)
        more = True
        while more:
            device = writer.begin_page(page)
            more, _ = story.place(frame)
            story.draw(device)
            writer.end_page()
        writer.close()
    except Exception:
        raise ConversionError("Could not make the PDF.")
    return output.getvalue()


# Text to speech (1.80.0). Google's voices read Thai and English well and give an MP3
# straight away; offline engines such as eSpeak sound robotic in Thai.
TTS_LANGUAGES = {"th": "Thai", "en": "English"}
MAX_TTS_CHARACTERS = 5000


def text_to_mp3(text, workdir, language="th", slow=False, name="speech"):
    text = " ".join((text or "").split())
    if not text:
        raise ConversionError("Type or paste some text to read aloud.")
    if len(text) > MAX_TTS_CHARACTERS:
        raise ConversionError(
            f"Text to speech reads up to {MAX_TTS_CHARACTERS:,} characters at a time; "
            f"this text has {len(text):,}. Split it into parts."
        )
    if language not in TTS_LANGUAGES:
        language = "th"
    try:
        from gtts import gTTS
    except ImportError:
        raise ConversionError(
            "Text to speech needs the gTTS package, which is not installed on this server. "
            "Run the app with Docker to use it."
        )
    output = workdir / f"{name}.mp3"
    try:
        gTTS(text, lang=language, slow=bool(slow), timeout=30).save(str(output))
    except Exception as error:
        # gTTS raises its own errors for network trouble and plain ones for odd input.
        raise ConversionError(
            "Could not make the speech: the server could not reach Google's text-to-speech "
            "service. Check the internet connection and try again."
        ) from error
    if not output.exists() or output.stat().st_size == 0:
        raise ConversionError("Could not make the speech: the result was empty.")
    return output
