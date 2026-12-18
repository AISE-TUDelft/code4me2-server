"""Celery tasks for asynchronous account emails (verification and password reset)."""

from App import App
from backend.email_utils import send_reset_password_email, send_verification_email
from celery_app.celery_app import celery
from utils import create_uuid


@celery.task
def send_verification_email_task(user_id: str, user_email: str, user_name: str):
    """Generate a verification token, store it in Redis, and send the email."""
    verification_token = create_uuid()

    app = App.get_instance()
    app.get_redis_manager().set(
        "email_verification",
        verification_token,
        {"user_id": user_id},
        force_reset_exp=True,
    )

    if not send_verification_email(user_email, user_name, verification_token):
        raise RuntimeError(f"Verification email delivery failed for user {user_id}")


@celery.task
def send_reset_password_email_task(user_id: str, user_email: str, user_name: str):
    """Generate a password reset token, store it in Redis, and send the email."""
    reset_token = create_uuid()

    app = App.get_instance()
    app.get_redis_manager().set(
        "password_reset",
        reset_token,
        {"user_id": user_id, "email": user_email},
        force_reset_exp=True,
    )
    send_reset_password_email(user_email, user_name, reset_token)
