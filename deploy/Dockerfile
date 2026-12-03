# DataX 真实执行需要 Java 8（DataX 对 Java 9+ 兼容性差）：从 Temurin 镜像拷贝 JRE，
# 避免在 python:slim 基础镜像里找不到可用的 Java 8。
FROM eclipse-temurin:8-jre-jammy AS jre8

FROM python:3.10-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 供 app 容器内的 DataX 子进程使用（DATAX_HOME/bin/datax.py）
COPY --from=jre8 /opt/java/openjdk /opt/java/openjdk
ENV JAVA_HOME=/opt/java/openjdk
ENV PATH="${JAVA_HOME}/bin:${PATH}"

COPY app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
