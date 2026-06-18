import logging
from fastapi import FastAPI, HTTPException
from mail_service import TempMailService
from contextlib import asynccontextmanager

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("API")

mail_service = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global mail_service
    logger.info("Initializing TempMailService (Singleton)...")
    mail_service = TempMailService()
    yield
    if mail_service:
        await mail_service.close()
        logger.info("TempMailService closed.")


app = FastAPI(
    title="TempMail Automation API",
    description="API для роботи з тимчасовою поштою tempail.com",
    lifespan=lifespan,
)


@app.get("/api/email")
async def get_email():
    """Повертає поточну тимчасову адресу"""
    try:
        email = await mail_service.get_current_email()
        if not email:
            raise HTTPException(status_code=500, detail="Could not retrieve email")
        return {"email": email}
    except Exception as e:
        logger.error(f"Error in GET /api/email: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/inbox")
async def get_inbox():
    """Повертає список вхідних повідомлень"""
    try:
        inbox = await mail_service.get_inbox()
        return inbox
    except Exception as e:
        logger.error(f"Error in GET /api/inbox: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/email/refresh")
async def refresh_email_get():
    """Генерує нову тимчасову адресу (GET)"""
    try:
        new_email = await mail_service.refresh_email()
        return {"refresh": new_email}
    except Exception as e:
        logger.error(f"Error in GET /api/email/refresh: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/email/{msg_id}")
async def get_message(msg_id: str):
    if msg_id == "refresh":
        try:
            new_email = await mail_service.refresh_email()
            return {"refresh": new_email}
        except Exception as e:
            logger.error(f"Error in GET /api/email/refresh (fallback): {e}")
            raise HTTPException(status_code=500, detail=str(e))
    try:
        content = await mail_service.get_message_content(msg_id)
        if not content:
            raise HTTPException(status_code=404, detail="Message not found")
        return content
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in GET /api/email/{msg_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=5000)
