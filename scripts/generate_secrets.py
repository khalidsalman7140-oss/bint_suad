"""Run locally; copy the two generated secrets to your .env or Render secret fields."""
import secrets
print('WEBHOOK_SECRET=' + secrets.token_urlsafe(48))
print('ADMIN_PASSWORD=' + secrets.token_urlsafe(32))
