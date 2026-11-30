from pathlib import Path
import sys,os,json,subprocess as s
p=Path(os.environ["RUN"])
m=Path(os.environ["METHOD"])
sys.path.insert(0,str(m))
from akoflow.sql_contract import SNAPSHOT_QUERY
from akoflow.real_task import check_snapshot
py=sys.executable
db=os.environ["DB"];net=db+'-net'
cfg=json.loads((p/'connection.json').read_text())
port=cfg['port'];pw=cfg['password']
remote=os.environ["CONFIG"]
daemon=os.environ["DAEMON"]
def run(*args,**kw):return s.run(args,check=True,**kw)
for route,host,portnum in [(net,db,5432),('bridge','host.docker.internal',port)]:
 for login,password,sql,expect in [('pilot_reader',pw,SNAPSHOT_QUERY,'ok'),('pilot_reader',pw,'select count(*) from (select i.endereco_id from public.instituicao i join public.endereco e using (endereco_id) limit 1) x','join'),('pilot_reader','bad','select 1','authentication failed'),('postgres',pw,'select 1','authentication failed'),('pilot_reader',pw,'begin read write; update public.mantenedora set municipio_id=municipio_id where false; rollback','permission denied')]:
  res=s.run(['docker','run','--rm','--pull=never','--network',route,'-e','PGPASSWORD','postgres:16-alpine','psql','-XwAt','-h',host,'-p',str(portnum),'-U',login,'-d','jabuti_sql','-v','ON_ERROR_STOP=1','-c',sql],env=dict(os.environ,PGPASSWORD=password),capture_output=True)
  if expect=='ok':
   assert res.returncode==0,res.stderr
   check_snapshot(res.stdout,cfg['snapshot'])
  elif expect=="join":assert res.returncode==0 and res.stdout.strip()==b"1",res.stderr
  else:assert res.returncode and expect.encode() in res.stderr,res.stderr
  with (p/'probes.log').open('a') as f:print(route,login,expect,'PASS',file=f)
run('docker','exec','-i','--user','0',daemon,'sh','-ec','umask 077; set -C; cat > "$1"; chmod 400 "$1"','sh',remote,input=(p/'connection.json').read_bytes())
