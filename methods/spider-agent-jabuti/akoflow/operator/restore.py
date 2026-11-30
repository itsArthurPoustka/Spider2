from pathlib import Path
import os,sys,subprocess as s,json,secrets,uuid,hashlib,time
p=Path(os.environ["RUN"])
repo=Path(os.environ["REPO"])
method=Path(os.environ["METHOD"])
sys.path[:0]=[str(method),str(method/'jabuti_db')]
from load_dump import CORE_14_TABLES
from akoflow.sql_contract import SNAPSHOT_QUERY
db=os.environ["DB"]
net=db+'-net'
dump=repo/'JABUTI-SQL/jabuti_sql.dump'
def cmd(*args,env=None,input=None):
 return s.check_output(args,text=True,env=env,input=input).strip()
def docker(*args,**kw):return cmd('docker',*args,**kw)
def sql(q):return docker('exec','-i','-e','PGPASSWORD',db,'psql','-XwAt','-U','postgres','-d','jabuti_sql','-v','ON_ERROR_STOP=1',env=dict(os.environ,PGPASSWORD=admin),input=q)
def save(n,x): (p/n).write_text(json.dumps(x,indent=2))
if any((p/name).exists() for name in ("private.json","connection.json","snapshot.json")):
 raise SystemExit("Choose a fresh RUN directory for each restore")
admin=secrets.token_hex(32); reader=secrets.token_hex(32)
os.umask(0o077)
save('private.json',[admin,reader])
docker('network','create',net)
docker('run','--name',db,'--network',net,'-p','127.0.0.1::5432','--mount','type=bind,source='+str(dump)+',target=/input.dump,readonly','--pull=never','-d','-e','POSTGRES_PASSWORD','-e','POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256','-e','POSTGRES_DB=jabuti_sql','postgres:16-alpine',env=dict(os.environ,POSTGRES_PASSWORD=admin))
for i in range(60):
 if docker('inspect','-f','{{.State.Running}}',db)=='true' and s.run(['docker','exec',db,'pg_isready','-h','127.0.0.1'],capture_output=True).returncode==0:break
 time.sleep(.5)
sql('create role datalake_user nologin')
def restore(*args):
 docker('exec','-e','PGPASSWORD',db,'pg_restore','--exit-on-error','--no-owner','--no-privileges','-U','postgres','-d','jabuti_sql',*args,'/input.dump',env=dict(os.environ,PGPASSWORD=admin))
restore('--section=pre-data')
restore('--data-only',*[x for t in CORE_14_TABLES for x in ('-t',t)])
restore('--section=post-data')
for v in sql("select matviewname from pg_matviews where schemaname='public' order by 1").splitlines():sql('refresh materialized view public.'+v)
counts={t:int(sql('select count(*) from public.'+t)) for t in [*CORE_14_TABLES,'instituicao_estoca_produto']}
assert counts['mantenedora'] and not counts['instituicao_estoca_produto']
import re
ddl=repo/'methods/spider-agent-jabuti/examples/local_jabuti_016/ddl.sql'
names=sorted(re.findall(r'^CREATE (?:MATERIALIZED VIEW|VIEW|TABLE) public\.([a-z_]+)\b',ddl.read_text(),re.M))
inventory=sql("select relname from pg_class where relnamespace='public'::regnamespace and relkind in ('r','v','m','p') order by 1").splitlines()
assert names==inventory and len(names)==19,(names,inventory)
relations=', '.join('public.'+name for name in names)
sql("create role pilot_reader login password '"+reader+"'; revoke create,temp on database jabuti_sql from public; revoke create on schema public from public; grant usage on schema public to pilot_reader; grant select on "+relations+" to pilot_reader; alter role pilot_reader set default_transaction_read_only=on;")
privs=sql("select relname,has_table_privilege('pilot_reader',oid,'select'),has_table_privilege('pilot_reader',oid,'insert,update,delete,truncate,references,trigger') from pg_class where relnamespace='public'::regnamespace and relkind in ('r','v','m','p') order by 1").splitlines()
assert privs==[n+'|t|f' for n in names]
save('scope.json',dict(relations=names,select_and_any_write=privs,ddl_sha256=hashlib.sha256(ddl.read_bytes()).hexdigest()))
port=int(docker('port',db,'5432/tcp').rsplit(':',1)[1])
obs=sql('set role pilot_reader;'+SNAPSHOT_QUERY).splitlines()[-1].split('|')
assert obs[-1]=='t'
save('restore.json',dict(tables=counts,profile='core14',stages=['pre-data','14 table data','post-data','refresh views']))
sha=hashlib.file_digest(dump.open('rb'),'sha256').hexdigest()
assert sha=='ccc3324edd811fe2ae3062387759ee005947f2729cbd1009177392922e8f877b'
snap=dict(pair_id=str(uuid.uuid4()),archive_sha256=sha,source_revision=cmd('git','-C',str(repo/'JABUTI-SQL'),'rev-parse','HEAD'),restore_profile='core14',restore_log_sha256=hashlib.sha256((p/'restore.json').read_bytes()).hexdigest(),cluster_id=sql('select system_identifier from pg_control_system()'),server_version_num=obs[2],table_sha256=obs[3])
save('snapshot.json',snap)
save('connection.json',dict(host='host.docker.internal',port=port,password=reader,snapshot=snap))
print(counts,snap)
