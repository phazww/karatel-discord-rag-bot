"""
HTTP API для генерации эмбеддингов через BAAI/bge-m3.

Endpoint:
    POST /embed
    Body: {"texts": ["текст1", "текст2", ...]}
    Response: {"embeddings": [[...], [...], ...]}
"""

import logging
import os

from flask import Flask, jsonify, request
from sentence_transformers import SentenceTransformer

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("embedding-api")

app = Flask(__name__)

# Загрузка модели при старте
MODEL_NAME = os.getenv("EMBEDDING_MODEL", "BAAI/bge-m3")

logger.info("Loading model: %s ...", MODEL_NAME)
model = SentenceTransformer(MODEL_NAME)
logger.info("Model loaded! Dimension: %d", model.get_sentence_embedding_dimension())


@app.route("/embed", methods=["POST"])
def embed():
    """Генерирует embeddings для списка текстов."""
    data = request.get_json()
    if not data or "texts" not in data:
        return jsonify({"error": "Missing 'texts' field"}), 400

    texts = data["texts"]
    if not isinstance(texts, list) or len(texts) == 0:
        return jsonify({"error": "'texts' must be a non-empty list"}), 400

    # Ограничение батча (защита от OOM)
    if len(texts) > 64:
        return jsonify({"error": "Max 64 texts per request"}), 400

    embeddings = model.encode(texts, normalize_embeddings=True)
    result = embeddings.tolist()

    return jsonify({
        "embeddings": result,
        "dim": model.get_sentence_embedding_dimension(),
        "count": len(result),
    })


@app.route("/health", methods=["GET"])
def health():
    """Health check."""
    return jsonify({
        "status": "ok",
        "model": MODEL_NAME,
        "dim": model.get_sentence_embedding_dimension(),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
