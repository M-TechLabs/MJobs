# Build context: infra/local-runner. No source checkout or credentials are copied.
# Both local image IDs must be independently resolved before an approved build.
FROM sha256:a6112eb2efc48e7a459fca36fc65997c41c71d5d9e4b04a8f92284a59631e310 AS listener
FROM sha256:539b5b5f28eff774e5d3b45134afedf0da11e87b00835a670d7cb5808d779bb0
USER root
COPY --from=listener /var/lib/mjobs-runner/runner/ /opt/mjobs/runner-template/
COPY db-runner-pilot/contract.py db-runner-pilot/runtime.py db-runner-pilot/guard.py db-runner-pilot/job-started.sh db-runner-pilot/input-binding.json db-runner-pilot/pilot_job.py /opt/mjobs/b1/
# Used by the stdin-only listener mode; the image holds no config and registers nothing.
COPY jit-runner/jit_config.py /opt/mjobs/b1/jit_config.py
RUN chown -R root:root /opt/mjobs && chmod -R go-w /opt/mjobs && chmod 755 /opt/mjobs/b1/*.py /opt/mjobs/b1/job-started.sh && chmod 644 /opt/mjobs/b1/input-binding.json && mkdir -m 755 /opt/mjobs/b1/admission && mkdir -p /work /evidence && chown 1001:1001 /work /evidence && test ! -e /opt/mjobs-main-integration/source
USER 1001:1001
WORKDIR /work
ENV ACTIONS_RUNNER_HOOK_JOB_STARTED=/opt/mjobs/b1/job-started.sh
ENTRYPOINT ["/usr/local/bin/python", "-I", "/opt/mjobs/b1/runtime.py"]
CMD ["refuse"]
