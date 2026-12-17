FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_PATH=/data/alerted_events.json \
    POLL_SECONDS=280 \
    POLL_INTERVAL_SECONDS=5 \
    VOLUME_UPDATE_SECONDS=120
WORKDIR /app
COPY . .
# Keep image construction limited to syntax validation. The full test suite
# is run separately in CI, not during Railway's production image build.
RUN python -m py_compile skyfair247_source.py skyfair247_alert.py odds_api_tennis_volume.py tennis_betfair_volume.py match_identity.py
CMD ["python", "skyfair247_alert.py"]
