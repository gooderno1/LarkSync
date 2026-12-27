import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiFetchForAccount } from "../../lib/api";
import { confirm } from "../ui/confirm-dialog";
import { fileRequest, selection, primaryButton, surfaceButton, type FileContext, type WorkspaceScope } from "./workspaceApi";

type Mode = "file" | "workset";
type Member = { path: string; sha256: string; size: number; baseline: string; cloud: string; version?: string | null };
type Ref = { source: string; syntax: string; target?: string; fragment?: string; status: string };
type Report = {
  entry: string; proof: string; original: string; members: Member[]; references: Ref[];
  complete: boolean; unresolved: number; unsynced: number; external: number; nonstandard: number;
  duplicate_names: number; pdf_pages: number; total_bytes: number;
};
type Pin = {
  id: string; mode: Mode; created_at: number; entry: string; damaged: boolean; repaired?: number;
  links: number; pdf_pages: number; files: number; total_bytes: number;
};
type Recovery = { directory: string; entry: string; verified: number; references: number };

const label: Record<string,string> = {
  confirmed: "与同步记录一致", changed: "有本地改动", unbound: "未映射", pending: "尚待核对", protected: "已保护",
  local: "本地可读", missing: "未找到文件", excluded: "受规则保护或路径受限", outside: "超出任务范围",
  unreadable: "文件无法读取", ambiguous: "多个同名目标", external: "外部链接", embedded: "内嵌内容", anchor: "文内锚点",
  malformed: "无法解析目标", encoding: "无法按 UTF-8 核验", too_large: "超过 32 MiB，未解析引用",
  unknown: "未在线核验", same: "飞书字节一致", different: "内容或修订不一致",
  revision: "飞书修订与同步记录一致", unavailable: "无法核对飞书版本",
};
const ok = new Set(["local", "external", "embedded", "anchor"]);
const pageSize = 25;
function size(value:number) {
  if(value < 1024) return value + " 字节";
  if(value < 1024*1024) return (value/1024).toFixed(1)+" KiB";
  return (value/1024/1024).toFixed(1)+" MiB";
}

function ReferenceRows({ data }: { data:Report }) {
  const [view,setView] = useState<"all" | "issues" | "members">(data.unresolved ? "issues" : "all");
  const [page,setPage] = useState(0);
  const refs = view === "issues" ? data.references.filter(r=>!ok.has(r.status)) : data.references;
  const start = page*pageSize;
  const end = start+pageSize;
  const count = view==="members" ? data.members.length : refs.length;
  return <section className="space-y-2">
    <div className="flex flex-wrap gap-2">
      {(["all","issues","members"] as const).map((key,index)=>
        <button key={key} type="button" className={surfaceButton+" aria-pressed:bg-[#e7f0ff]"} aria-pressed={view===key}
          onClick={()=>{setPage(0);setView(key);}}>{["全部引用","待处理","文件明细"][index]} {[data.references.length,data.unresolved,data.members.length][index]}</button>)}
    </div>
    <div className="divide-y divide-[#e1ebf7] rounded-lg border border-[#d7e4f5] px-3">
      {!count && <p className="py-3 text-[#52657a]">{view==="issues" ? "没有待处理的本地引用" : "未发现本地或外部引用"}</p>}
      {view==="members" ? data.members.slice(start,end).map(m=>
        <details key={m.path} className="py-2">
          <summary className="cursor-pointer break-all">{m.path} · {size(m.size)} · {label[m.baseline]} · {label[m.cloud]}</summary>
          <code className="select-text break-all">SHA-256 {m.sha256}</code>
          {m.version && <p>已核对的修订号 {m.version}</p>}
        </details>) : refs.slice(start,end).map((r,i)=>
        <div key={start+i} className="break-all py-2">
          <span className={ok.has(r.status) ? "text-[#52657a]" : "font-semibold text-amber-800"}>{label[r.status] || r.status}</span>
          {r.syntax === "nonstandard" && <span className="ml-2 text-amber-800">非标准写法</span>}
          <p className="select-text">{r.source}{r.target && " → "+r.target+(r.fragment ? "#"+r.fragment : "")}</p>
        </div>)}
    </div>
    {count>pageSize && <div className="flex items-center justify-between">
      <button type="button" className={surfaceButton} disabled={!page} onClick={()=>setPage(page-1)}>前一页</button>
      <span>{start+1}–{Math.min(end,count)} / {count}</span>
      <button type="button" className={surfaceButton} disabled={end>=count} onClick={()=>setPage(page+1)}>后一页</button>
    </div>}
  </section>;
}

export function FileWorksets(props: FileContext & { openPins: () => void }) {
  const [verified,setVerified]=useState<Report>();
  const [notice,setNotice]=useState("");
  const [error,setError]=useState("");
  const [busy,setBusy]=useState(false);
  const query=useQuery({
    queryKey:["workset",props.accountId,props.taskId,props.file.binding],
    queryFn:({signal})=>fileRequest<Report>(props,"references",selection(props.file),signal),
    retry:false,gcTime:0,refetchOnWindowFocus:false,
  });
  const data=verified || query.data;
  async function act(mode: Mode | "verify") {
    if(!data || busy) return;
    setBusy(true);props.setBusy(true);setNotice("");setError("");
    try {
      const remote=mode==="verify";
      const message=remote ?
        "将从飞书读取已映射且允许下载的普通文件，并核对在线文档修订号。可能产生下载流量，不会访问文中的网址。" :
        mode==="workset" ? "固定本机当前的 "+data.members.length+" 个文件，共 "+size(data.total_bytes)+"。保留原相对路径。外部链接只保留文字。"
          : "只保护当前文件，不包含本地引用目标。";
      if(!await confirm({tone:"warning",title:remote?"核对飞书内容？":"固定到本机归档？",
          description:props.file.path+"\n"+message,confirmLabel:remote?"确认核验":"确认固定"})) return;
      const body={...selection(props.file),proof:data.proof};
      if(remote){
        setVerified(await fileRequest<Report>(props,"verify-references",body));
      }else{
        const pin=await fileRequest<Pin>(props,"pin",{...body,mode});
        setNotice("已固定到本机，"+pin.files+" 个文件，"+pin.links+" 处引用。"+(pin.repaired ? "已按摘要补回 "+pin.repaired+" 份缺失内容。" : ""));
      }
    }catch(e){setError(e instanceof Error ? e.message : "核验未完成，请重新检查");}
    finally{setBusy(false);props.setBusy(false);}
  }
  return <section className="space-y-3 text-xs leading-5 text-[#34475f]">
    {query.isFetching && <p role="status">正在核验本地文件和多级引用…</p>}
    {(query.error || error) && <p role="alert" className="rounded-lg bg-amber-50 p-3 text-amber-900">{error || query.error?.message}</p>}
    {data && <>
      <div className="space-y-1 rounded-xl border border-[#d7e4f5] bg-[#f6f9fd] p-3">
        <h4 className="text-sm font-semibold text-[#102033]">{data.complete?"本地工作集可固定":data.unresolved+" 处引用需要处理"}</h4>
        <p>当前文件{label[data.original]}。本机共 {data.members.length} 个文件，{size(data.total_bytes)}，其中 {data.unsynced} 个尚未与同步记录确认一致。</p>
        <p>共 {data.references.length} 处引用 · {data.pdf_pages} 处 PDF 页码 · {data.duplicate_names} 组同名文件 · {data.external} 处外部链接</p>
        {data.nonstandard>0 && <p className="text-amber-800">{data.nonstandard} 处非标准写法可能无法点击，归档保留原文。</p>}
        {verified && <p>在线核对发现 {data.members.filter(m=>m.cloud==="same").length} 个普通文件字节一致，{data.members.filter(m=>m.cloud==="revision").length} 份在线文档修订一致。其他文件请查看明细。</p>}
        <p>飞书中的相对链接和页码跳转未验证。归档只保存本机文件，外部网址不会被下载。</p>
      </div>
      <div className="flex flex-wrap gap-2">
        <button className={primaryButton} type="button" disabled={busy || query.isFetching || !data.complete || !!error} onClick={()=>void act("workset")}>固定完整工作集</button>
        <button className={surfaceButton} type="button" disabled={busy || query.isFetching || !!error} onClick={()=>void act("file")}>仅固定当前文件</button>
        <button className={surfaceButton} type="button" disabled={busy || query.isFetching || !!error} onClick={()=>void act("verify")}>核对飞书内容</button>
        {busy && <span role="status">正在处理，请稍候…</span>}
      </div>
      {notice && <div className="rounded-lg bg-emerald-50 p-3 text-emerald-950" role="status">{notice}
        <button type="button" className="ml-2 font-medium underline" disabled={busy} onClick={props.openPins}>查看归档</button></div>}
    </>}
    <button className="font-semibold text-[#2456d6] disabled:opacity-50" type="button" disabled={busy || query.isFetching}
      onClick={()=>{setVerified(undefined);setError("");setNotice("");void query.refetch();}}>重新检查本机</button>
    {data && <ReferenceRows key={data.proof} data={data}/>}
  </section>;
}

export function PinnedFiles(props: WorkspaceScope & { setBusy: (value:boolean)=>void }) {
  const [busy,setBusy]=useState(false);
  const [result,setResult]=useState<Recovery>();
  const [error,setError]=useState("");
  const query=useQuery({
    queryKey:["workset-pins",props.accountId,props.taskId],
    queryFn:({signal})=>apiFetchForAccount<Pin[]>("/sync/tasks/"+encodeURIComponent(props.taskId)+"/files/pins",props.accountId,{signal}),
    retry:false,gcTime:0,refetchOnWindowFocus:false,
  });
  async function recover(pin:Pin){
    if(busy || pin.damaged)return;
    setBusy(true);props.setBusy(true);setError("");setResult(undefined);
    try{
      if(!await confirm({tone:"warning",title:"恢复到独立的新目录？",confirmLabel:"确认恢复",
        description:pin.entry+"\n在同步范围外恢复 "+pin.files+" 个本机归档文件并校验内容。原路径和飞书内容都将保持不变。"}))return;
      setResult(await fileRequest<Recovery>(props,"recover",{id:pin.id}));
    }catch(e){setError(e instanceof Error ? e.message : "恢复未确认");}
    finally{setBusy(false);props.setBusy(false);}
  }
  return <section className="space-y-3 text-xs leading-5 text-[#34475f]">
    <h3 className="text-sm font-semibold">此任务的本机归档</h3>
    <p>按当前设备和任务分别保存。恢复时保留原来的目录结构。此处的固定版本随本机数据保存，请另行备份重要资料。</p>
    {(query.isFetching || busy) && <p role="status">正在核对归档…</p>}
    {(query.error || error) && <p role="alert">{error || query.error?.message}</p>}
    {result && <div role="status" className="select-text break-all rounded-lg bg-emerald-50 p-3 text-emerald-950">
      通过校验的文件有 {result.verified} 个，已保留 {result.references} 处引用。<br/>新目录 {result.directory}<br/>主文件 {result.entry}
    </div>}
    {query.data?.length===0 && <p className="rounded-lg bg-[#f6f9fd] p-3">还没有固定版本。选择文件，打开「引用与归档」即可固定。</p>}
    {query.data?.map(pin=>
      <article className="space-y-2 rounded-xl border border-[#d7e4f5] p-3" key={pin.id}>
        <h4 className="break-all text-sm font-semibold text-[#102033]">{pin.entry}</h4>
        {!pin.damaged && <>
          <p>{pin.mode==="file"?"仅当前文件":"本地工作集"} · {new Date(pin.created_at*1000).toLocaleString()} · {size(pin.total_bytes)}</p>
          <p>{pin.files} 个文件 · {pin.links} 处引用 · {pin.pdf_pages} 处 PDF 页码 · 版本 {pin.id.slice(0,12)}</p>
          <button className={surfaceButton} type="button" disabled={busy} onClick={()=>void recover(pin)}>恢复到新目录</button>
        </>}
      </article>)}
  </section>;
}
