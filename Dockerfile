# evcc-battery-planner as one small image.
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    # No .pyc files, so the image runs with a read-only root filesystem.
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

WORKDIR /app
COPY backend/pyproject.toml ./
COPY backend/src ./src
RUN pip install .

# The commit the image was built from. Declared late, so a new commit does not invalidate the
# layers above.
ARG REVISION=""
ENV REVISION=$REVISION

# Unprivileged, so the files in the mounted data directory belong to a real account on the host
# rather than to root.
RUN mkdir -p /data && chown 1000:1000 /data
USER 1000:1000

# Healthy while a plan has been made within the last three planning intervals.
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "-m", "evcc_battery_planner.healthcheck"]
ENTRYPOINT ["evcc-battery-planner"]
CMD ["run"]
