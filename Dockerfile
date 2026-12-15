FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATE_PATH=/data/alerted_events.json \
    POLL_SECONDS=280 \
    POLL_INTERVAL_SECONDS=5 \
    VOLUME_UPDATE_SECONDS=120
WORKDIR /app
COPY . .
RUN python -m py_compile skyfair247_source.py skyfair247_alert.py odds_api_tennis_volume.py tennis_betfair_volume.py match_identity.py \
 && python -m unittest -v test_skyfair247_source.py test_match_identity.py test_resource_a_matching.py test_alert_delivery.py test_full_feed_monitoring.py test_odds_api_tennis_volume.py
CMD ["python", "skyfair247_alert.py"]
