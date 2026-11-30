# Current execution architecture

There are three executable paths. A host process runs the adapted batch benchmark, a host or container process can run one atomic task, and the workflow generator emits a specification intended to call the atomic path. The last path adds a second container owner and changes the meaning of file paths, DNS names, current directory and process status. A stored batch result is evidence only for its own path.

## Data preparation and execution

1. Offline setup reads the source questions and SQL and writes a combined 69-row manifest, one task directory per ID and optional gold CSVs. The DB loader creates the PostgreSQL schema, restores selected tables and refreshes views. Setup and gold generation are separate from prediction. The question manifest currently carries evaluator-only data into the controller. [Setup](../../methods/spider-agent-jabuti/setup_jabuti.py#L98) · [DB loader](../../methods/spider-agent-jabuti/jabuti_db/load_dump.py#L318)
2. The batch runner reads selected records, creates/reuses an experiment directory, configures the PostgreSQL task type and drives PromptAgent. Spider provisions a tool container, stages the chosen example, executes actions and collects a trajectory. Afterwards the batch submission extractor follows the declared answer or literal and the adapter scores the resulting CSVs. [Batch](../../methods/spider-agent-jabuti/run.py#L142) · [Extraction](../../methods/spider-agent-jabuti/get_jabuti_submission_data.py#L128)
3. The atomic runner reads one record, checks its output path, configures the sandbox and network, then runs the same agent loop. It has separate normalization, retry, cleanup and telemetry paths. The tool environment is a Docker client. It requests a **sibling** from the daemon that owns the socket. Python controllers also open the inspected mount source in their own namespace. [Atomic runner](../../methods/spider-agent-jabuti/run_single_task.py#L401) · [Sandbox creation](../../methods/spider-agent-jabuti/spider_agent/envs/spider_agent.py#L115) · [Mount-derived path](../../methods/spider-agent-jabuti/spider_agent/controllers/python.py#L15)
4. The generated graph has one preflight, one activity per selected ID, and one fan-in evaluator. It uses a common outer image, relative Python script names and an absolute output root derived from model and task. The activities contain control dependencies and resource strings. They declare no attempt-level output names, publication manifest, workspace seed, runtime network attachment or Docker socket for the outer Python SDK. [Generator](../../methods/spider-agent-jabuti/akoflow/generate_akoflow_workflow.py#L190) · [Smoke YAML](../../methods/spider-agent-jabuti/akoflow/workflow_smoke.yaml#L1)
5. In AkôFlow, importing a definition, obtaining a plan, and starting a real execution are distinct actions. The local Docker adapter sets the activity cwd to its prepared workspace. The recipe installs scripts in `/app`. Using `python run_single_task.py` in the new cwd therefore depends on a seed or installation step absent from the YAML. A control dependency does not create an external `/shared/output` mount. [Runner image recipe](../../methods/spider-agent-jabuti/akoflow/README_AKOFLOW.md#L84) · [Release importer](https://github.com/UFFeScience/akoflow/blob/v1.0.36/internal/api/requests/workflow.go#L192) · [Local launch](https://github.com/UFFeScience/akoflow/blob/v1.0.36/internal/provider/local/adapter.go#L142)
6. Local artifact verification looks for files and compares CSV digests. Its optional API path searches response content for task names. SQLite ingestion is a separate, derived analytical store. The engine's own database records execution, transfer and handle facts independently. [Verifier](../../methods/spider-agent-jabuti/akoflow/verify_akoflow_run.py#L691) · [Analytics ingestion](../../methods/spider-agent-jabuti/provenance/ingest_provenance_sqlite.py#L220) · [Engine evidence](akoflow.md)

## Execution sequence

The diagram traces the intended generated workflow on Desktop. Calls below a failed precondition are conditional. The installed instance had zero workflow definitions during the investigation.

```mermaid
sequenceDiagram
    actor U as Researcher
    participant E as AkôFlow daemon
    participant D as Docker Engine in Linux VM
    participant R as Prediction activity / Python controller
    participant S as Spider tool sandbox
    participant M as LLM endpoint
    participant P as JABUTI PostgreSQL
    participant V as Evaluation activity
    U->>E: Import definition, select plan, request real run
    E->>D: Launch preflight in its workspace
    Note over E,D: Preflight checks DB and model list from its own container
    opt Preflight completed and task is dispatched
        E->>D: Launch one prediction activity per selected task
        D->>R: Start shell in engine workspace
        R->>R: Load task and prepare output or temporary staging
        R->>D: SDK requests sibling with a source bind and DB network
        D->>S: Resolve source on daemon side and mount at /workspace
        R->>R: Copy example resources using inspected mount source
        loop Until Terminate, stop condition or error
            R->>M: Send current messages and inference parameters
            M-->>R: Return action text
            R->>D: Execute tool command in sandbox
            D->>S: Run Bash or file operation
            opt PostgreSQL query
                S->>P: psql query or CSV export
                P-->>S: Result
            end
            S-->>R: Tool observation via Docker
        end
        R->>R: Collect output, close sandbox, classify, write artifacts
        R-->>E: Process exit status via Docker
    end
    opt Required predecessors completed
        E->>V: Launch evaluator in its own workspace
        V->>V: Discover CSVs under model path and compare to gold
        V-->>E: Return evaluation status
    end
```

For a host batch run the host Python process occupies R's position. It talks directly to the daemon, and its CWD, filesystem and LLM loopback have different meanings. A successful host run does not traverse the engine launch, predecessor transfer or evaluation-workspace boundaries.

## Filesystem and authority map

| Owner and namespace | Data/path and authority | Consequence for the current pipeline |
| --- | --- | --- |
| macOS user and Docker CLI | Repository, input bundles, ignored nested corpus and historical results under the user's home. The CLI talks to its selected Docker context. | An absolute host path may reach the VM through Docker Desktop file sharing. Creating a directory at the sealed macOS root is a separate operation. |
| Docker Desktop Linux VM / Docker daemon | Owns containers, networks, volume data and bind resolution. | A path supplied by an SDK in an activity denotes a source on the daemon side. Identical path strings in two containers do not establish shared bytes. [Docker bind mounts](https://docs.docker.com/engine/storage/bind-mounts/) |
| AkôFlow daemon container | Trusted control plane with its Docker socket, engine SQLite in `/app/storage`, artifact store and named `/tmp/akoflow/workspace` volume. | Socket authority belongs to the control plane. It is not automatically inherited by activity containers. [Installed configuration measurements](observations.md) |
| Local Docker activity | With the Desktop volume configured, the release adapter mounts the **entire workspace volume** and sets cwd to the activity root. In bind mode it mounts the prepared activity root. Image layers, `/app`, private `/tmp` and engine workspaces have different owners. | Cwd provides naming, not access control. An unrestricted shell in the stock Desktop activity would receive a broader mount than its own task. Local Docker launch has no benchmark network flag in this path. [Release launch arguments](https://github.com/UFFeScience/akoflow/blob/v1.0.36/internal/provider/local/adapter.go#L142) |
| Outer runner | Opens `logs/`, a task log and the model/task output path. If the path contains a colon, it creates a temporary mount directory in its own namespace, passes it to Spider, later copies back and removes it. | The default tagged model triggers staging. Even an identically mounted shared output directory would leave this temporary source in the outer container's filesystem. [Staging](../../methods/spider-agent-jabuti/run_single_task.py#L643) · [Copy-back](../../methods/spider-agent-jabuti/run_single_task.py#L684) |
| Spider sibling | Receives one RW bind at `/workspace`, usually on `spider-net`, with PostgreSQL settings. The model directs Bash/Create/Edit actions here. Setup and file reconciliation include controller-side reads and writes. | A different, empty or missing bind source breaks staging or output collection. Adding controller-only mounts to this tool would change what the model can access. [Setup](../../methods/spider-agent-jabuti/spider_agent/envs/spider_agent.py#L45) · [Controller](../../methods/spider-agent-jabuti/spider_agent/controllers/python.py#L15) |
| PostgreSQL service | Persistent `jabuti_pgdata`, network `spider-net`, SQL executed under the configured identity. Compose publishes port 5432 and configures trust and the `postgres` user. | Shared mutable database state can couple tasks and invalidate a gold comparison. A deployment guide's proposed reader role is not selected by the current runner. [Compose](../../methods/spider-agent-jabuti/jabuti_db/docker-compose.yml#L4) · [Runner](../../methods/spider-agent-jabuti/run_single_task.py#L499) |
| LLM service | PromptAgent's Python process sends requests. Its default loopback is inside R for an activity and on the host for a host run. | Successful host inference or a DB probe in S establishes neither model connectivity from R nor DB connectivity from preflight. [Provider selection](../../methods/spider-agent-jabuti/spider_agent/agent/models.py#L101) |
| Evaluator and historical stores | Gold CSVs and full task records belong to trusted evaluation. The current evaluator discovers flat/nested CSVs under the model path. The engine observes its workspace. Optional SQLite ingestion uses a separately supplied results directory. | An outer writable image layer or an external path can disappear with its container, evade engine observation or survive into the wrong cohort. Historical files and live engine records need an explicit join. [Evaluation](../../methods/spider-agent-jabuti/evaluate_jabuti.py#L248) · [Local observation](https://github.com/UFFeScience/akoflow/blob/v1.0.36/internal/provider/local/adapter.go#L293) |

On remote Linux an operator may run a native daemon and a local Docker engine on the same host. With a remote Docker context, the daemon resolves binds on the remote host. A bridge network belongs to one engine. Multi-node deployments therefore require separately validated service routes and workspace transfer. The local evidence and the outstanding remote checks are recorded in [infrastructure](infrastructure.md).
