FROM python:3.12-alpine
RUN apk add --no-cache openssh-client && pip install --no-cache-dir "websockets>=12.0,<16.0"
WORKDIR /app
COPY wave_engine.py /app/wave_engine.py
COPY server.py /app/server.py
COPY panel.py /app/panel.py
COPY speakers.json /app/speakers.json
COPY ma_plugin /app/ma_plugin
COPY start.sh /app/start.sh
RUN chmod +x /app/start.sh
CMD ["/app/start.sh"]
