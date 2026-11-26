"""Device-local, owner-scoped wardrobe, place and style presets."""

import base64
import binascii
import io
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from PIL import Image, ImageOps

from core.miya_picture_intent import PictureSelection

INPUT_LIMIT = 5 * 1024 * 1024
MAX_PER_KIND = 32
KINDS = ("outfit", "place", "style")


def normalized_reference(encoded: str) -> bytes:
    try:
        raw = base64.b64decode(encoded, validate=True)
        if not raw or len(raw) > INPUT_LIMIT:
            raise ValueError("参考图须小于 5 MiB。")
        with Image.open(io.BytesIO(raw)) as image:
            if (image.format not in ("PNG", "JPEG", "WEBP", "BMP") or image.width * image.height > 24_000_000
                    or getattr(image, "n_frames", 1) != 1):
                raise ValueError("请选择单帧 PNG、JPEG、WebP 或 BMP，且不超过 2400 万像素。")
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
            # Construct a clean image to drop EXIF, text chunks and other source metadata.
            clean = Image.new("RGB", image.size)
            clean.paste(image)
            out = io.BytesIO()
            clean.save(out, format="PNG")
            return out.getvalue()
    except (OSError, binascii.Error, Image.DecompressionBombError) as exc:
        raise ValueError("无法打开参考图，请选择有效的 PNG、JPEG、WebP 或 BMP。") from exc


class CreativeLibrary:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS presets (
                owner TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL,
                name TEXT NOT NULL, description TEXT NOT NULL, image BLOB,
                PRIMARY KEY (owner, id))""")
            return db
        except Exception:
            db.close()
            raise

    def claim_autonomous_drawing(self, now: float) -> bool:
        """One attempt per installation per rolling day, including failed attempts."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS auto_drawing (slot INTEGER PRIMARY KEY, started REAL NOT NULL)")
            last = db.execute("SELECT started FROM auto_drawing WHERE slot=1").fetchone()
            if last and now - last[0] < 86400:
                return False
            db.execute("INSERT OR REPLACE INTO auto_drawing VALUES (1, ?)", (now,))
            return True

    def list(self, owner: str, include_style: bool = True) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id, kind, name, description, image IS NOT NULL AS has_image "
                              "FROM presets WHERE owner=? AND (? OR kind != 'style') ORDER BY kind, name, id",
                              (owner, include_style))
            return [{**row, "has_image": bool(row["has_image"])} for row in rows]

    def save(self, owner: str, entry_id: UUID | None, kind: str, name: str, description: str,
             encoded: str | None) -> str:
        name, description = name.strip(), description.strip()
        if kind not in KINDS or not name or not description:
            raise ValueError("请填写素材名称和描述。")
        if kind == "style" and (encoded == "" or (entry_id is None and not encoded)):
            raise ValueError("请为画风参考选择一张图片。")
        png = normalized_reference(encoded) if encoded else None
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if entry_id is not None:
                cursor = db.execute("UPDATE presets SET name=?, description=?, "
                                    "image=CASE WHEN ? THEN image ELSE ? END WHERE owner=? AND id=? AND kind=?",
                                    (name, description, encoded is None, png, owner, str(entry_id), kind))
                if not cursor.rowcount:
                    raise LookupError("找不到这条素材。")
                return str(entry_id)
            count = db.execute("SELECT COUNT(*) FROM presets WHERE owner=? AND kind=?", (owner, kind)).fetchone()[0]
            if kind == "style" and count:
                raise ValueError("只能设置一张偏好画风图，请编辑现有画风参考。")
            if count >= MAX_PER_KIND:
                raise ValueError("这类素材已达到 32 条，请先删除不需要的条目。")
            key = str(uuid4())
            db.execute("INSERT INTO presets VALUES (?, ?, ?, ?, ?, ?)", (owner, key, kind, name, description, png))
            return key

    def delete(self, owner: str, key: UUID) -> None:
        with closing(self._connect()) as db, db:
            if not db.execute("DELETE FROM presets WHERE owner=? AND id=?", (owner, str(key))).rowcount:
                raise LookupError("找不到这条素材。")

    def image(self, owner: str, key: UUID) -> bytes:
        with closing(self._connect()) as db:
            row = db.execute("SELECT image FROM presets WHERE owner=? AND id=?", (owner, str(key))).fetchone()
            if not row or row["image"] is None:
                raise LookupError("找不到这张素材图。")
            return row["image"]

    def style(self, owner: str) -> bytes | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT image FROM presets WHERE owner=? AND kind='style'", (owner,)).fetchone()
        return row["image"] if row else None

    def selection(self, owner: str, choice: PictureSelection) -> tuple[dict, bytes | None]:
        parameters = {"style_mode": "life"}
        png = None
        if choice.outfit_id is None and choice.place_id is None:
            return parameters, png
        with closing(self._connect()) as db:
            # Clothing images are preview only; no identity or other role gets reused for clothes.
            outfit = db.execute("SELECT name, description FROM presets WHERE owner=? AND id=? AND kind='outfit'",
                                (owner, str(choice.outfit_id))).fetchone() if choice.outfit_id else None
            place = db.execute("SELECT name, description, image FROM presets WHERE owner=? AND id=? AND kind='place'",
                               (owner, str(choice.place_id))).fetchone() if choice.place_id else None
        if (choice.outfit_id and not outfit) or (choice.place_id and not place):
            raise LookupError("找不到所选衣服或地点，请重新选择。")
        if outfit:
            parameters["outfit"] = f"{outfit['name']}：{outfit['description']}"
        if place:
            parameters["scene"] = f"{place['name']}：{place['description']}"
            png = place["image"]
        return parameters, png
