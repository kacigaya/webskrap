import subprocess,time
with open('stats.txt','w') as f:
    while True:
        print(time.monotonic(),subprocess.getoutput('typeperf "\\Processor(_Total)\\% Processor Time" "\\PhysicalDisk(_Total)\\Avg. Disk Queue Length" "\\Memory\\Available MBytes" -sc 2'),file=f,flush=True)
