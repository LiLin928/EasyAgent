import json, httpx
from pathlib import Path
env = {}
for line in Path('.env').read_text(encoding='utf-8').splitlines():
    if '=' in line and not line.strip().startswith('#'):
        k, v = line.split('=', 1); env[k.strip()] = v.strip()
key = env.get('DEEPSEEK_API_KEY')

def call(messages, tools):
    payload = {"model": "deepseek-chat", "messages": messages, "stream": True, "stream_options": {"include_usage": True}}
    if tools:
        payload["tools"] = tools
    with httpx.Client(timeout=60) as c:
        with c.stream("POST", "https://api.deepseek.com/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=payload) as r:
            print('status', r.status_code)
            if r.status_code != 200:
                print('body:', r.read()[:1200])
            else:
                n = 0
                for line in r.iter_lines():
                    if line.strip():
                        n += 1
                        if n < 25: print(line[:220])
                print('lines', n)

tools = [{"type":"function","function":{"name":"exit_plan_mode","description":"Present plan.","parameters":{"type":"object","additionalProperties":False,"properties":{"plan":{"type":"string"}},"required":["plan"]}}}]
p = "D:/x/t.txt"
msgs = [
 {"role":"user","content":"在项目文件夹下面创建一个 hello.txt"},
 {"role":"assistant","content":None,"tool_calls":[{"id":"c0","type":"function","function":{"name":"glob","arguments":json.dumps({"pattern":"*"})}}]},
 {"role":"tool","tool_call_id":"c0","content":"D:/x/t.txt"},
 {"role":"assistant","content":"I will create hello.txt."},
 {"role":"user","content":"You have not submitted the plan for review yet. Call the exit_plan_mode tool (it is available in your tool list): a Markdown plan starting with a '# ' heading..."},
 {"role":"assistant","content":None,"tool_calls":[{"id":"c1","type":"function","function":{"name":"read_file","arguments":json.dumps({"path":p})}}]},
 {"role":"tool","tool_call_id":"c1","content":"1+8"},
]
call(msgs, tools)
