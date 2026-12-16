"""
Authentication API routes.
Handles user registration, login, profile retrieval, and password reset.
"""
from datetime import datetime, timedelta
import secrets
import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Request
from app.core.limiter import limiter
from sqlmodel import Session, select
from pydantic import BaseModel, EmailStr

from app.core.database import get_session
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    get_current_user
)
from app.models.user import User
from app.models.password_reset import PasswordResetToken
from app.models.user_preferences import UserPreferences
from app.core.config import settings
from app.services.resend_email import resend_email_service, send_admin_notification
from app.schemas.user import (
    UserCreate,
    UserLogin,
    UserResponse,
    UserProfile,
    TokenResponse
)
from app.utils.validators import validate_email, validate_password

router = APIRouter(tags=["Authentication"])


class GoogleTokenRequest(BaseModel):
    """Schema for Google OAuth token."""
    token: str



@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("5/minute")
async def register(
    request: Request,
    user_data: UserCreate,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session)
):
    """
    Register a new user account.

    Returns JWT access token upon successful registration.
    """
    # Validate email
    email_valid, email_error = validate_email(user_data.email)
    if not email_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=email_error
        )

    # Validate password
    password_valid, password_error = validate_password(user_data.password)
    if not password_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=password_error
        )

    # Check if user already exists (email)
    existing_user = session.exec(
        select(User).where(User.email == user_data.email)
    ).first()

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    
    # Generate username from email (before @)
    base_username = user_data.email.split("@")[0]
    username = base_username
    counter = 1
    
    # Ensure username is unique
    while session.exec(select(User).where(User.username == username)).first():
        username = f"{base_username}_{secrets.token_hex(2)}"
        counter += 1

    # Create new user
    hashed_password = hash_password(user_data.password)
    new_user = User(
        email=user_data.email,
        username=username,
        password_hash=hashed_password
    )

    session.add(new_user)
    session.commit()
    session.refresh(new_user)

    # Create user preferences with defaults
    preferences = UserPreferences(user_id=new_user.id)
    session.add(preferences)
    session.commit()

    # Send welcome email (non-blocking)
    background_tasks.add_task(
        resend_email_service.send_welcome,
        new_user.email,
        new_user.username
    )
    background_tasks.add_task(
        send_admin_notification, resend_email_service.send_new_user_notification,
        user_id=str(new_user.id), username=new_user.username,
    )
    
    # Create access token
    access_token = create_access_token(data={"sub": str(new_user.id)})

    return TokenResponse(
        access_token=access_token,
        user=UserResponse.model_validate(new_user)
    )


@router.post("/login", response_model=TokenResponse)
@limiter.limit("5/minute")
def login(
    request: Request,
    credentials: UserLogin,
    session: Session = Depends(get_session)
):
    """
    Login with email and password.

    Returns JWT access token upon successful authentication.
    """
    # Find user by email
    user = session.exec(
        select(User).where(User.email == credentials.email)
    ).first()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password"
        )

    # Check if user has a password (Google-only users don't)
    if user.password_hash is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This account was created with Google login and has no password set. Please sign in with Google, or use 'Forgot Password' to set a password."
        )

    # Verify password
    if not verify_password(credentials.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password"
        )

    # Check if user is active (not banned)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been deactivated. Please contact support."
        )

    # Create access token
    access_token = create_access_token(data={"sub": str(user.id)})

    # Update last login
    user.last_login = datetime.utcnow()
    session.add(user)
    session.commit()
    session.refresh(user)

    return TokenResponse(
        access_token=access_token,
        user=UserResponse.model_validate(user)
    )


@router.post("/google", response_model=TokenResponse)
@limiter.limit("10/minute")
async def google_login(
    request: Request,
    payload: GoogleTokenRequest,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session)
):
    """
    Login or register using Google OAuth token.
    
    Verifies the Google access token, finds or creates user, and returns JWT.
    """
    # Verify the Google token by calling Google's UserInfo API
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {payload.token}"}
            )
            
            if response.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid Google token"
                )
            
            google_user_info = response.json()
        except httpx.RequestError:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Failed to verify Google token"
            )
    
    # Extract email from Google response
    email = google_user_info.get("email")
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email not provided by Google"
        )
    
    # Check if user exists
    user = session.exec(
        select(User).where(User.email == email)
    ).first()
    
    if not user:
        # Create new user with no password (Google-only user)
        # Generate username from email (before @)
        base_username = email.split("@")[0]
        username = base_username
        counter = 1
        
        # Ensure username is unique
        while session.exec(select(User).where(User.username == username)).first():
            username = f"{base_username}_{secrets.token_hex(2)}"
            counter += 1
        
        user = User(
            email=email,
            username=username,
            password_hash=None  # Google users don't have a password
        )
        session.add(user)
        session.commit()
        session.refresh(user)

        # Create user preferences for new Google user
        preferences = UserPreferences(user_id=user.id)
        session.add(preferences)
        session.commit()

        # Send welcome email
        await resend_email_service.send_welcome(user.email, user.username)
        background_tasks.add_task(
            send_admin_notification, resend_email_service.send_new_user_notification,
            user_id=str(user.id), username=user.username,
        )

    # Check if user is active (not banned)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been deactivated. Please contact support."
        )

    # Create access token
    access_token = create_access_token(data={"sub": str(user.id)})
    
    # Update last login
    user.last_login = datetime.utcnow()
    session.add(user)
    session.commit()
    session.refresh(user)
    
    return TokenResponse(
        access_token=access_token,
        user=UserResponse.model_validate(user)
    )


@router.get("/me", response_model=UserProfile)
def get_current_user_profile(
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session)
):
    """
    Get current authenticated user's profile with stats.

    Requires valid JWT token.
    """
    # Count user statistics
    total_checkins = 0
    total_events_submitted = len(current_user.submitted_events)

    return UserProfile(
        id=current_user.id,
        email=current_user.email,
        username=current_user.username,
        is_admin=current_user.is_admin,
        created_at=current_user.created_at,
        total_checkins=total_checkins,
        total_events_submitted=total_events_submitted
    )


# ============================================================
# PASSWORD RESET ENDPOINTS
# ============================================================

class ForgotPasswordRequest(BaseModel):
    """Request body for forgot password endpoint."""
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    """Request body for reset password endpoint."""
    token: str
    new_password: str


class MessageResponse(BaseModel):
    """Generic message response."""
    message: str


@router.post("/forgot-password", response_model=MessageResponse)
@limiter.limit("3/minute")
async def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
    session: Session = Depends(get_session)
):
    """
    Request a password reset email.
    
    Always returns success message to prevent email enumeration.
    """
    # Generic success message (shown regardless of whether email exists)
    success_message = "If an account with that email exists, we've sent a password reset link."
    
    # Find user by email
    user = session.exec(
        select(User).where(User.email == payload.email)
    ).first()
    
    if not user:
        # Return success even if user doesn't exist (security)
        return MessageResponse(message=success_message)
    
    # Delete any existing tokens for this email (cleanup)
    existing_tokens = session.exec(
        select(PasswordResetToken).where(PasswordResetToken.email == payload.email)
    ).all()
    for token in existing_tokens:
        session.delete(token)
    
    # Generate new token
    raw_token = secrets.token_urlsafe(32)
    hashed_token = hash_password(raw_token)  # Hash for storage security
    
    # Calculate expiration
    expires_at = datetime.utcnow() + timedelta(minutes=settings.PASSWORD_RESET_EXPIRE_MINUTES)
    
    # Create and save token
    reset_token = PasswordResetToken(
        email=payload.email,
        token=hashed_token,
        expires_at=expires_at
    )
    session.add(reset_token)
    session.commit()
    
    # Send transactional email with the raw token in the link
    email_sent = await resend_email_service.send_password_reset(payload.email, raw_token)
    
    if not email_sent:
        # Log the error but still return success for security
        import logging
        logging.error("Password reset token was stored but email delivery failed")
    
    return MessageResponse(message=success_message)


@router.post("/reset-password", response_model=MessageResponse)
@limiter.limit("3/minute")
def reset_password(
    request: Request,
    payload: ResetPasswordRequest,
    session: Session = Depends(get_session)
):
    """
    Reset password using a valid token.
    
    Token must be valid and not expired.
    """
    # Validate new password
    password_valid, password_error = validate_password(payload.new_password)
    if not password_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=password_error
        )
    
    # Find all non-expired tokens for verification
    # We need to check all tokens since we hash them
    all_tokens = session.exec(
        select(PasswordResetToken).where(
            PasswordResetToken.expires_at > datetime.utcnow()
        )
    ).all()
    
    # Find matching token
    matching_token = None
    for token_record in all_tokens:
        if verify_password(payload.token, token_record.token):
            matching_token = token_record
            break
    
    if not matching_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token"
        )
    
    # Find user
    user = session.exec(
        select(User).where(User.email == matching_token.email)
    ).first()
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User not found"
        )
    
    # Update password
    user.password_hash = hash_password(payload.new_password)
    session.add(user)
    
    # Delete the used token
    session.delete(matching_token)
    
    # Also delete any other tokens for this email
    other_tokens = session.exec(
        select(PasswordResetToken).where(PasswordResetToken.email == matching_token.email)
    ).all()
    for token in other_tokens:
        session.delete(token)
    
    session.commit()
    
    return MessageResponse(message="Password has been reset successfully. You can now login with your new password.")
