FROM public.ecr.aws/lambda/python:3.12@sha256:88a20996273ecb6fffece1d3bd52e5adc02336e3ac138f4af216d4076a904e0b
COPY runtime/admin-requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt --target ${LAMBDA_TASK_ROOT}
ENV PGSSLROOTCERT=/var/task/botocore/cacert.pem
COPY backend/src/llm_gateway ${LAMBDA_TASK_ROOT}/llm_gateway
CMD ["llm_gateway.admin_runtime.handler"]
