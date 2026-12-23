# The image of an agent: tarkan's server laid over the project's own image, which
# has to bring python3 for the server, claude, and a USER other than root.
# tarkan build fills in the names in braces.
FROM {project_image}
# server.py, and those of PROMPT.md, setup.sh and warmup.sh that the agent has.
COPY --chmod=0755 files/ /opt/tarkan/
# The name on the Agent Card.
ENV TARKAN_AGENT={agent}
# Replaces the project's own ENTRYPOINT and CMD. The wakeup probe needs the server,
# so the golden snapshot waits for the warmup; a failed warmup fails the build.
ENTRYPOINT ["sh", "-c", "if [ -f /opt/tarkan/warmup.sh ]; then bash /opt/tarkan/warmup.sh || exit 1; fi; exec python3 -u /opt/tarkan/server.py"]
