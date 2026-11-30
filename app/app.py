import json
import logging
import math
import os
import socket
import time
import uuid
from datetime import datetime, timezone

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException
from prometheus_client import (
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    CONTENT_TYPE_LATEST,
)
from sklearn.ensemble import IsolationForest


APP_NAME = "AI DevOps Monitoring Application"
APP_VERSION = "1.1.0"
APP_ENV = os.getenv("APP_ENV", "production")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024


# Structured JSON logging
class JSONFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
        })


handler = logging.StreamHandler()
handler.setFormatter(JSONFormatter())
app.logger.handlers.clear()
app.logger.addHandler(handler)
app.logger.setLevel(logging.INFO)
app.logger.propagate = False


# Prometheus metrics
REQUEST_COUNT = Counter(
    "app_http_requests_total",
    "Total HTTP requests handled by the application",
    ["method", "endpoint", "status"],
)

REQUEST_LATENCY = Histogram(
    "app_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "endpoint"],
)

AI_ANOMALY_REQUESTS = Counter(
    "app_ai_anomaly_requests_total",
    "Total AI anomaly detection requests",
)

AI_ANOMALY_OBSERVATIONS = Counter(
    "app_ai_anomaly_observations_total",
    "Number of anomalous observations detected",
)

AI_LAST_ANOMALY_COUNT = Gauge(
    "app_ai_last_anomaly_count",
    "Number of anomalies detected in the latest successful request",
)


@app.before_request
def start_request():
    g.request_start_time = time.perf_counter()
    g.request_id = str(uuid.uuid4())


@app.after_request
def record_metrics(response):
    request_id = getattr(g, "request_id", None)

    if request_id:
        response.headers["X-Request-ID"] = request_id

    if request.path != "/metrics":
        endpoint = request.url_rule.rule if request.url_rule else "unmatched"

        REQUEST_COUNT.labels(
            request.method,
            endpoint,
            str(response.status_code),
        ).inc()

        start = getattr(g, "request_start_time", None)

        if start is not None:
            REQUEST_LATENCY.labels(
                request.method,
                endpoint,
            ).observe(time.perf_counter() - start)

    return response


@app.errorhandler(HTTPException)
def handle_http_exception(error):
    return jsonify({
        "error": error.name,
        "request_id": getattr(g, "request_id", None),
    }), error.code


@app.errorhandler(Exception)
def handle_unexpected_exception(error):
    app.logger.exception(
        "Unhandled application exception request_id=%s",
        getattr(g, "request_id", "unknown"),
    )

    return jsonify({
        "error": "Internal Server Error",
        "request_id": getattr(g, "request_id", None),
    }), 500


@app.route("/")
def home():
    return jsonify({
        "application": APP_NAME,
        "status": "running",
        "hostname": socket.gethostname(),
        "version": APP_VERSION,
    })


@app.route("/health")
def health():
    return jsonify({"status": "healthy"}), 200


@app.route("/ready")
def readiness():
    return jsonify({"status": "ready"}), 200


@app.route("/api/info")
def info():
    return jsonify({
        "application": APP_NAME,
        "version": APP_VERSION,
        "environment": APP_ENV,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })


@app.route("/api/anomaly/detect", methods=["POST"])
def detect_anomalies():
    AI_ANOMALY_REQUESTS.inc()

    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({
            "error": "A valid JSON object is required"
        }), 400

    values = payload.get("values")

    if not isinstance(values, list) or not 8 <= len(values) <= 1000:
        return jsonify({
            "error": "Provide between 8 and 1000 numeric values"
        }), 400

    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        for value in values
    ):
        return jsonify({
            "error": "All values must be finite numbers"
        }), 400

    features = [[float(value)] for value in values]

    model = IsolationForest(
        n_estimators=100,
        contamination=0.1,
        random_state=42,
        n_jobs=1,
    )

    labels = model.fit_predict(features)
    scores = model.decision_function(features)

    results = [
        {
            "index": index,
            "value": float(value),
            "status": "anomaly" if labels[index] == -1 else "normal",
            "anomaly_score": round(float(scores[index]), 6),
        }
        for index, value in enumerate(values)
    ]

    anomaly_count = int(sum(1 for label in labels if label == -1))

    if anomaly_count:
        AI_ANOMALY_OBSERVATIONS.inc(anomaly_count)

    AI_LAST_ANOMALY_COUNT.set(anomaly_count)

    app.logger.info(
        "Anomaly detection completed request_id=%s observations=%d anomalies=%d",
        g.request_id,
        len(values),
        anomaly_count,
    )

    return jsonify({
        "algorithm": "IsolationForest",
        "observations": len(values),
        "anomaly_count": anomaly_count,
        "results": results,
    })


@app.route("/metrics")
def metrics():
    return Response(
        generate_latest(),
        content_type=CONTENT_TYPE_LATEST,
    )


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
