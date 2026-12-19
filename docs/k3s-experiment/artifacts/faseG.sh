#!/bin/bash
L=/root/k3s-exp/tiempos.log
echo "FASE_G_INICIO $(date +%s.%N)" >> $L
python3 - <<'PYEOF' > /root/k3s-exp/faseG_result.json 2>&1
import json, time, urllib.request
URL="http://127.0.0.1:8830/v1/chat/completions"
prompts=["Escribe un resumen breve de que es Kubernetes en español.","Cuentame un chiste corto sobre servers.","Que es una VM en 2 lines?","Explica que es Docker en una frase.","Lista 3 beneficios de Linux.","Cuantos bits tiene un byte?","Escribe una funcion hola mundo en python.","Resume que es una GPU en una linea."]
res=[]
for i,p in enumerate(prompts):
    body=json.dumps({"model":"Qwen3.8-Flash-Next","messages":[{"role":"user","content":p}],"max_tokens":64,"temperature":0}).encode()
    t0=time.time()
    try:
        r=json.loads(urllib.request.urlopen(urllib.request.Request(URL,data=body,headers={"Content-Type":"application/json"}),timeout=180).read())
        t1=time.time()
        u=r.get("usage",{})
        ct=u.get("completion_tokens") or 0
        pt=u.get("prompt_tokens") or 0
        res.append({"i":i,"lat":round(t1-t0,2),"ct":ct,"pt":pt,"tok_s":round(ct/(t1-t0),1) if ct and t1>t0 else None,"finish":r["choices"][0].get("finish_reason")})
    except Exception as e:
        res.append({"i":i,"err":str(e)[:150]})
print(json.dumps(res))
oks=[x for x in res if x.get("tok_s")]
if oks:
    lats=sorted(x["lat"] for x in oks)
    print("SUMMARY n=%d avg_tok_s=%.1f p50_lat=%.2f"%(len(oks),sum(x["tok_s"] for x in oks)/len(oks),lats[len(lats)//2]))
PYEOF
nvidia-smi --query-gpu=memory.used,utilization.gpu --format=csv,noheader >> $L 2>&1
echo "FASE_G_FIN $(date +%s.%N)" >> $L
echo G_DONE >> /root/k3s-exp/faseG.marker
