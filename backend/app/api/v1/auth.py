from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.security import (
    create_access_token,
    hash_password,
    verify_password,
)
from app.db.models import User
from app.db.session import get_db
from app.schemas import LoginIn, RegisterIn, TokenOut, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    body: RegisterIn,
    db: AsyncSession = Depends(get_db),
) -> UserOut:
    email = str(body.email).lower()

    existing = await db.scalar(select(User).where(User.email == email))

    if existing:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Email already registered",
        )

    user = User(
        email=email,
        password_hash=hash_password(body.password),
        full_name=body.full_name.strip(),
    )

    db.add(user)

    try:
        await db.commit()
        await db.refresh(user)
    except IntegrityError:
        # Handles the race where two requests register the same email.
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Email already registered",
        ) from None

    return UserOut.model_validate(user)


@router.post("/login", response_model=TokenOut)
async def login(
    body: LoginIn,
    db: AsyncSession = Depends(get_db),
) -> TokenOut:
    email = str(body.email).lower()

    user = await db.scalar(select(User).where(User.email == email))

    if user is None or not verify_password(body.password, user.password_hash) or not user.is_active:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid email or password",
        )

    return TokenOut(
        access_token=create_access_token(user.id),
        token_type="bearer",
    )


@router.get("/me", response_model=UserOut)
async def me(
    user: User = Depends(get_current_user),
) -> UserOut:
    return UserOut.model_validate(user)
