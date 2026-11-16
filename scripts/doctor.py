"""Configuration-only preflight. Does not print credentials or call external APIs."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.config import Settings
try:
    s=Settings()
    s.webhook_endpoint
except Exception:
    print('فشل الإعداد: راجعي .env؛ OWNER_TELEGRAM_ID موجب، وأسرار قوية ورابط HTTPS صحيح.')
    sys.exit(1)
print('نجح التحقق البنيوي للإعدادات فقط. لم يتم التحقق من صلاحية المفاتيح أو اتصال الخدمات.')
