# The local dependency image supplies Python packages only. Its /app contains
# benchmark and evaluator data and must never become a prediction image layer.
ARG DEPENDENCY_IMAGE=spider-agent-runner:latest
ARG PYTHON_IMAGE=python:3.11
FROM ${DEPENDENCY_IMAGE} AS packages
FROM ${PYTHON_IMAGE} AS runtime
COPY --from=packages /usr/local/lib/python3.11/site-packages/ /usr/local/lib/python3.11/site-packages/
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1

FROM runtime AS offline-tool
# Only the shell and its runtime loader/libraries enter the tool's private root.
RUN set -eu; root=/opt/jabuti-tool; mkdir -p "$root/bin" "$root/workspace" "$root/tmp"; \
    cp /bin/bash "$root/bin/bash"; ldd /bin/bash | awk '/=> \// {print $3} /^[[:space:]]*\// {print $1}' > /tmp/bash-libs; \
    for lib in $(cat /tmp/bash-libs); do cp -L --parents "$lib" "$root"; done; \
    chmod 1777 "$root/tmp"; chroot "$root" /bin/bash -c '[[ -d /workspace ]]'
FROM offline-tool AS prediction
COPY run_single_task.py ./
COPY spider_agent/ ./spider_agent/
COPY akoflow/pilot_runner.py akoflow/pilot_fixture.py akoflow/sql_contract.py ./akoflow/
COPY akoflow/pilot_images/fixture/input/ ./pilot-input/

FROM runtime AS evaluation
COPY evaluate_jabuti.py evaluate_local_pilot.py ./
COPY akoflow/pilot_images/fixture/gold/ ./pilot-gold/

FROM spider_agent_jabuti-image:latest AS query-client
RUN set -eu; root=/opt/client-root; mkdir -p "$root/bin" "$root/etc"; \
    set -- /usr/lib/postgresql/*/bin/psql; test "$#" -eq 1; client="$1"; \
    cp "$client" "$root/bin/psql"; ldd "$client" | awk '/=> \// {print $3} /^[[:space:]]*\// {print $1}' > /tmp/psql-libs; \
    for lib in $(cat /tmp/psql-libs); do cp -L --parents "$lib" "$root"; done; \
    printf 'pilot:x:62037:62037:pilot:/workspace:/bin/bash\n' > "$root/etc/passwd"

FROM prediction AS sql-prediction
COPY --from=query-client /opt/client-root/ /opt/jabuti-tool/
COPY akoflow/sql_contract.py ./akoflow/
COPY akoflow/pilot_images/sql-fixture/input/ ./pilot-input/
RUN chroot /opt/jabuti-tool /bin/psql --version

FROM runtime AS sql-evaluation
COPY evaluate_jabuti.py evaluate_local_pilot.py ./
COPY akoflow/sql_contract.py ./akoflow/
COPY akoflow/pilot_images/sql-fixture/gold/ ./pilot-gold/

FROM sql-prediction AS cohort-prediction
COPY akoflow/pilot_images/sql-cohort/input/ /app/pilot-cohort/input/
FROM sql-evaluation AS cohort-evaluation
COPY akoflow/pilot_images/sql-cohort/gold/ /app/pilot-cohort/gold/

FROM offline-tool AS real-prediction
COPY --from=query-client /opt/client-root/ /opt/jabuti-tool/
COPY run_single_task.py ./
COPY spider_agent/ ./spider_agent/
COPY akoflow/pilot_runner.py akoflow/pilot_fixture.py akoflow/sql_contract.py akoflow/real_task.py ./akoflow/
COPY akoflow/pilot_images/real-input/tasks.jsonl akoflow/pilot_images/real-input/bundle.json ./pilot-input/
COPY akoflow/pilot_images/real-input/local_jabuti_016/ ./pilot-input/local_jabuti_016/
RUN chroot /opt/jabuti-tool /bin/psql --version

FROM real-prediction AS live-prediction
COPY akoflow/live_task.py ./akoflow/
RUN set -eu; root=/opt/jabuti-tool; \
    for cmd in cat ls head grep; do \
      cp "/bin/$cmd" "$root/bin/$cmd"; \
      ldd "/bin/$cmd" | awk '/=> \// {print $3} /^[[:space:]]*\// {print $1}' > /tmp/live-libs; \
      for lib in $(cat /tmp/live-libs); do cp -L --parents "$lib" "$root"; done; \
    done
ENV PYTHONPATH=/app

FROM runtime AS real-evaluation
COPY evaluate_jabuti.py evaluate_local_pilot.py ./
COPY akoflow/sql_contract.py akoflow/real_task.py akoflow/pilot_fixture.py ./akoflow/
COPY akoflow/pilot_images/real-input/bundle.json ./real-bundle.json
COPY evaluation/gold/local_jabuti_016.csv ./pilot-gold/
COPY akoflow/pilot_images/real-input/gold-lineage.json ./gold-lineage.json

FROM offline-tool AS benchmark-prediction
COPY --from=query-client /opt/client-root/ /opt/jabuti-tool/
RUN set -eu; root=/opt/jabuti-tool; \
    for cmd in cat ls head grep tail wc cut sort; do \
      src="$(command -v "$cmd")"; \
      cp "$src" "$root/bin/$cmd"; \
      ldd "$src" | awk '/=> \// {print $3} /^[[:space:]]*\// {print $1}' > /tmp/benchmark-libs; \
      for lib in $(cat /tmp/benchmark-libs); do cp -L --parents "$lib" "$root"; done; \
    done
COPY spider_agent/ ./spider_agent/
COPY akoflow/pilot_runner.py akoflow/sql_contract.py akoflow/benchmark_task.py akoflow/generate_akoflow_workflow.py ./akoflow/
COPY akoflow/pilot_images/benchmark-input/ ./benchmark-input/
RUN chroot /opt/jabuti-tool /bin/psql --version
ENV PYTHONPATH=/app

FROM runtime AS benchmark-evaluation
COPY evaluate_jabuti.py ./
COPY akoflow/evaluate_benchmark_dag.py ./akoflow/
COPY examples/jabuti.jsonl ./examples/
COPY evaluation/gold/ ./evaluation/gold/
COPY akoflow/pilot_images/benchmark-input/roster.json ./benchmark-input/roster.json
ENV PYTHONPATH=/app

# Preserve the original default build target.
FROM evaluation AS default
