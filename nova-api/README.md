# nova-api

Backend for NOVAFORGE. Runs on Railway.

Start command (Railway -> Settings -> Deploy):
    uvicorn main:app --host 0.0.0.0 --port $PORT

Railway variables (set in Railway, never in GitHub):
    NOVA_API_KEY            long random string; the website sends it as X-API-Key
    NOVA_CAPITAL            e.g. 150000
    DATA_DIR                /data   (needs a Volume mounted at /data)
    TZ                      Asia/Kolkata
    ANTHROPIC_API_KEY       only if you use the AI chat
    NOVA_ALLOWED_ORIGINS    optional; default https://novaforges.in,https://www.novaforges.in
