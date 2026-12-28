FROM docker:29-cli AS docker

FROM python:3.12-slim
COPY --from=docker /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/libexec/docker/cli-plugins/

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY .streamlit ./.streamlit
RUN pip install --no-cache-dir .

# Download the search model now, so that a new container starts quickly.
ENV OPSVERITY_MODEL_DIR=/models
RUN python -c "from opsverity.knowledge.store import local_embedder; local_embedder()"

EXPOSE 8400 8501
ENTRYPOINT ["python", "-m"]
