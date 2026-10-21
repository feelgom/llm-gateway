FROM public.ecr.aws/lambda/microvms@sha256:c5b6c7ed901bd369018a22de329e8587dd7a848caaf21c7dab1153dc74385c36
RUN dnf install -y python3.12 python3.12-pip && dnf clean all
WORKDIR /app
COPY requirements.txt /tmp/requirements.txt
RUN python3.12 -m pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt
COPY llm_gateway /app/llm_gateway
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 LITELLM_LOCAL_MODEL_COST_MAP=True
EXPOSE 8080 8081
CMD ["python3.12", "-m", "llm_gateway.serve"]
