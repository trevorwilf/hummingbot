# The image in which the workflow `CI Tests` runs all tests. BASE is the stage `builder` of the Dockerfile of the bot:
#   docker build --target builder -t hummingbot-builder .
#   docker build --build-arg BASE=hummingbot-builder -t hummingbot-test -f test/Dockerfile .
#   docker run --rm --network none hummingbot-test
ARG BASE
FROM ${BASE}

# Two packages that only tests need. Without its dependencies the second one cannot change the packages of the bot.
RUN /opt/conda/envs/hummingbot/bin/python -m pip install --no-cache-dir scikit-learn && \
    /opt/conda/envs/hummingbot/bin/python -m pip install --no-cache-dir --no-deps eip712-structs

COPY . .

# The tests of `hbot update` look for a checkout. They never start git.
RUN mkdir -p .git

ENTRYPOINT ["/opt/conda/envs/hummingbot/bin/python", "test/run_in_parts.py"]
