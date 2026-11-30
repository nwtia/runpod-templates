FROM ghcr.io/ashleykleynhans/comfyui:cu124-py312-v0.38.0

RUN command -v python3 && command -v curl && command -v git && command -v fuser
RUN mv /pre_start.sh /pre_start-comfyui.sh
COPY --chmod=755 install.sh /opt/nwtia/install.sh
COPY bootstrap.py setup.lock.json /opt/nwtia/
COPY workflow.json /opt/nwtia/workflow.json
COPY --chmod=755 pre_start.sh /pre_start.sh
COPY nginx.conf /etc/nginx/nginx.conf
RUN python3 /opt/nwtia/bootstrap.py --initial-page > /opt/nwtia/initial-status.html && nginx -t

LABEL org.opencontainers.image.title="NWTIA Krea2 Photoreal"
LABEL org.opencontainers.image.description="One-click ComfyUI environment for the NWTIA Krea2 photoreal workflow"

