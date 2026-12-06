FROM python:3.12-alpine
LABEL io.modelcontextprotocol.server.name="io.github.talkingape/llm-cost-router-mcp"
LABEL org.opencontainers.image.source="https://github.com/talkingape/llm-cost-router-mcp"
WORKDIR /app
COPY router_core.py mcp_server.py generate_payhip_keys.py README.md LICENSE /app/
ENTRYPOINT ["python3", "/app/mcp_server.py"]
