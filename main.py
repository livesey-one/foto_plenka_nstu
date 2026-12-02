import os
import io
import uuid
import hmac
import hashlib
import secrets
import asyncio
from pathlib import Path
from contextlib import asynccontextmanager

from PIL import Image, ImageOps
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from database import engine, Base, get_db, AsyncSessionLocal, User, Photo, Vote

UPLOAD_DIR = Path("static/uploads")
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 МБ
MAX_IMAGE_SIDE = 1280


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    salt, key_hex = stored_hash.split("$")
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
    return hmac.compare_digest(dk.hex(), key_hex)


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def verify_csrf(request: Request, token: str | None) -> None:
    expected = request.session.get("csrf_token")
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=403, detail="Недействительный CSRF-токен")


def process_and_save_image(raw_bytes: bytes, dest_path: Path) -> None:
    """Сжимает фото, убирает EXIF-метаданные и сохраняет в WebP."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)

        clean_img = Image.new("RGB", img.size)
        clean_img.putdata(list(img.getdata()))
        clean_img.save(dest_path, format="WEBP", quality=82, optimize=True)


def enrich_photos(photos: list[Photo], current_user: User | None) -> list[dict]:
    """Считает лайки, дизлайки и текущий голос пользователя."""
    result = []
    for p in photos:
        likes = sum(1 for v in p.votes if v.value == 1)
        dislikes = sum(1 for v in p.votes if v.value == -1)
        user_vote = 0
        if current_user:
            for v in p.votes:
                if v.user_id == current_user.id:
                    user_vote = v.value
                    break
        result.append({
            "photo": p,
            "likes": likes,
            "dislikes": dislikes,
            "user_vote": user_vote,
        })
    return result


@asynccontextmanager
async def lifespan(app: FastAPI):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).where(User.username == "admin"))
        if not result.scalar_one_or_none():
            db.add(User(username="admin", password_hash=hash_password("admin123"), is_admin=True))
            await db.commit()
    yield


app = FastAPI(title="Фотопленка НГТУ", lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=os.getenv("SECRET_KEY", "change-me-in-prod-secret"))

app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


async def get_current_user(request: Request, db: AsyncSession = Depends(get_db)) -> User | None:
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


# --- Главная лента ---
@app.get("/")
async def feed(
    request: Request,
    msg: str | None = None,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    stmt = (
        select(Photo)
        .options(selectinload(Photo.author), selectinload(Photo.votes))
        .where(Photo.status == "approved")
        .order_by(Photo.created_at.desc())
    )
    photos = (await db.execute(stmt)).scalars().all()
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "items": enrich_photos(photos, user),
            "user": user,
            "msg": msg,
            "csrf_token": get_csrf_token(request),
        },
    )


# --- Профиль пользователя ---
@app.get("/profile/{username}")
async def profile(
    username: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_current_user),
):
    target = (await db.execute(select(User).where(User.username == username))).scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    is_owner_or_admin = bool(current_user and (current_user.id == target.id or current_user.is_admin))

    stmt = (
        select(Photo)
        .options(selectinload(Photo.author), selectinload(Photo.votes))
        .where(Photo.user_id == target.id)
        .order_by(Photo.created_at.desc())
    )
    if not is_owner_or_admin:
        stmt = stmt.where(Photo.status == "approved")

    photos = (await db.execute(stmt)).scalars().all()
    total_likes = sum(1 for p in photos for v in p.votes if v.value == 1)

    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "target": target,
            "items": enrich_photos(photos, current_user),
            "total_likes": total_likes,
            "is_owner_or_admin": is_owner_or_admin,
            "user": current_user,
            "csrf_token": get_csrf_token(request),
        },
    )


# --- API Лайков / Дизлайков ---
@app.post("/api/vote/{photo_id}")
async def vote_photo(
    photo_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if not user:
        return JSONResponse({"error": "Нужно войти в аккаунт"}, status_code=401)

    verify_csrf(request, request.headers.get("X-CSRF-Token"))
    data = await request.json()
    value = data.get("value")
    if value not in (1, -1):
        return JSONResponse({"error": "Некорректное значение"}, status_code=400)

    photo = (
        await db.execute(select(Photo).options(selectinload(Photo.votes)).where(Photo.id == photo_id))
    ).scalar_one_or_none()
    if not photo or photo.status != "approved":
        return JSONResponse({"error": "Фото не найдено"}, status_code=404)

    existing = next((v for v in photo.votes if v.user_id == user.id), None)
    if existing:
        if existing.value == value:
            await db.delete(existing)
            new_user_vote = 0
        else:
            existing.value = value
            new_user_vote = value
    else:
        db.add(Vote(user_id=user.id, photo_id=photo.id, value=value))
        new_user_vote = value

    await db.commit()

    votes = (await db.execute(select(Vote).where(Vote.photo_id == photo.id))).scalars().all()
    likes = sum(1 for v in votes if v.value == 1)
    dislikes = sum(1 for v in votes if v.value == -1)

    return JSONResponse({"likes": likes, "dislikes": dislikes, "user_vote": new_user_vote})


# --- Авторизация и регистрация ---
@app.get("/login")
async def login_page(request: Request, user: User | None = Depends(get_current_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="auth.html",
        context={"mode": "login", "user": None, "csrf_token": get_csrf_token(request)},
    )


@app.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    user = (await db.execute(select(User).where(User.username == username.strip()))).scalar_one_or_none()
    if not user or not verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context={
                "mode": "login",
                "error": "Неверный логин или пароль",
                "user": None,
                "csrf_token": get_csrf_token(request),
            },
            status_code=400,
        )
    request.session["user_id"] = user.id
    return RedirectResponse("/", status_code=303)


@app.get("/register")
async def register_page(request: Request, user: User | None = Depends(get_current_user)):
    if user:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="auth.html",
        context={"mode": "register", "user": None, "csrf_token": get_csrf_token(request)},
    )


@app.post("/register")
async def register_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    clean_name = username.strip()
    if len(clean_name) < 3 or len(password) < 4:
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context={
                "mode": "register",
                "error": "Логин от 3 символов, пароль от 4",
                "user": None,
                "csrf_token": get_csrf_token(request),
            },
            status_code=400,
        )

    exists = (await db.execute(select(User).where(User.username == clean_name))).scalar_one_or_none()
    if exists:
        return templates.TemplateResponse(
            request=request,
            name="auth.html",
            context={
                "mode": "register",
                "error": "Такой логин уже занят",
                "user": None,
                "csrf_token": get_csrf_token(request),
            },
            status_code=400,
        )

    new_user = User(username=clean_name, password_hash=hash_password(password), is_admin=False)
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    request.session["user_id"] = new_user.id
    return RedirectResponse("/", status_code=303)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


# --- Загрузка фото ---
@app.get("/upload")
async def upload_page(request: Request, user: User | None = Depends(get_current_user)):
    if not user:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="upload.html",
        context={"user": user, "csrf_token": get_csrf_token(request)},
    )


@app.post("/upload")
async def upload_photo(
    request: Request,
    caption: str = Form(""),
    csrf_token: str = Form(...),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if not user:
        return RedirectResponse("/login", status_code=303)
    verify_csrf(request, csrf_token)

    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        return templates.TemplateResponse(
            request=request,
            name="upload.html",
            context={
                "user": user,
                "error": "Файл слишком большой (максимум 5 МБ)",
                "csrf_token": get_csrf_token(request),
            },
            status_code=400,
        )

    filename = f"{uuid.uuid4().hex}.webp"
    file_path = UPLOAD_DIR / filename

    try:
        await asyncio.to_thread(process_and_save_image, content, file_path)
    except Exception:
        return templates.TemplateResponse(
            request=request,
            name="upload.html",
            context={
                "user": user,
                "error": "Не удалось обработать изображение. Загрузите корректный JPG, PNG или WEBP.",
                "csrf_token": get_csrf_token(request),
            },
            status_code=400,
        )

    status = "approved" if user.is_admin else "pending"
    photo = Photo(filename=filename, caption=caption.strip()[:300], status=status, user_id=user.id)
    db.add(photo)
    await db.commit()

    msg = "Фото опубликовано" if user.is_admin else "Фото отправлено на модерацию"
    return RedirectResponse(f"/?msg={msg}", status_code=303)


# --- Кабинет админа ---
@app.get("/admin")
async def admin_panel(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if not user or not user.is_admin:
        raise HTTPException(status_code=403, detail="Доступ только для администраторов")

    stmt = (
        select(Photo)
        .options(selectinload(Photo.author))
        .where(Photo.status == "pending")
        .order_by(Photo.created_at.asc())
    )
    pending_photos = (await db.execute(stmt)).scalars().all()
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={"photos": pending_photos, "user": user, "csrf_token": get_csrf_token(request)},
    )


@app.post("/admin/approve/{photo_id}")
async def approve_photo(
    photo_id: int,
    request: Request,
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if not user or not user.is_admin:
        raise HTTPException(status_code=403)
    verify_csrf(request, csrf_token)

    photo = (await db.execute(select(Photo).where(Photo.id == photo_id))).scalar_one_or_none()
    if photo:
        photo.status = "approved"
        await db.commit()
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/reject/{photo_id}")
async def reject_photo(
    photo_id: int,
    request: Request,
    csrf_token: str = Form(...),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user),
):
    if not user or not user.is_admin:
        raise HTTPException(status_code=403)
    verify_csrf(request, csrf_token)

    photo = (await db.execute(select(Photo).where(Photo.id == photo_id))).scalar_one_or_none()
    if photo:
        file_path = UPLOAD_DIR / photo.filename
        if file_path.exists():
            file_path.unlink()
        await db.delete(photo)
        await db.commit()
    return RedirectResponse("/admin", status_code=303)
