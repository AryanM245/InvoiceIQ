import sys,json
from .pipeline import Local
if __name__=='__main__':
    if sys.platform=='linux':
        import resource
        resource.setrlimit(resource.RLIMIT_AS,(3*1024**3,3*1024**3))
    def emit(value):
        print(json.dumps(value),flush=True)
    emit(Local().extract(sys.stdin.buffer.read(),sys.argv[1],sys.argv[2],emit))

