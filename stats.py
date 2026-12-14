import os,tempfile,time,threading
def probe(root):
    with tempfile.TemporaryFile(dir=root) as f,open(root[0]+'.latency','w') as log:
        print(root,file=log)
        while True:
            start=time.monotonic()
            f.seek(0)
            f.write(b'x'*4096)
            f.flush()
            os.fsync(f.fileno())
            print(start,time.monotonic()-start,file=log,flush=True)
            time.sleep(.5)
for root in (tempfile.gettempdir(),os.environ['RUNNER_TEMP']):
    threading.Thread(target=probe,args=(root,)).start()
