import { useEffect, useState } from "react";
import { BookOpen, ChartCandlestick, ChartColumn, ChartNoAxesCombined, ClipboardCheck, FlaskConical,
  History, LayoutDashboard, LogOut, Menu, Moon, PanelLeftClose, PanelLeftOpen, Search, Settings, Sun, Users } from "lucide-react";
import { Badge, Button, Dialog, Separator, Sheet, Tooltip } from "./ui";
import type { View } from "./financeTypes";
import type { Bootstrap } from "./shared";

export const peerQuestion = "NVDA vs AMD vs INTC 半导体同行对比";
const suggestions = ["NVDA 英伟达", peerQuestion, "远川制造今年前三季度利润增长，经营现金净流量为什么减少？"];
const entries = [
  ["overview", "总览看板", LayoutDashboard], ["memo", "智能投研", BookOpen],
  ["fundamentals", "财务分析", ChartColumn], ["market", "量价图表", ChartCandlestick],
  ["peers", "同行估值", Users], ["lab", "数据实验室", FlaskConical], ["tracking", "跟踪与复盘", ClipboardCheck],
] as const;
export type Destination = View | "tracking";
type Ask = (text: string) => void;

function Command({ask, close}: {ask: Ask; close: () => void}) {
  const [input, setInput] = useState("");
  const [index, setIndex] = useState(-1);
  const [composing, setComposing] = useState(false);
  const choices = suggestions.filter(item => item.toLowerCase().includes(input.trim().toLowerCase()));
  function choose(value: string) {
    if (!value.trim()) return;
    close();
    ask(value.trim());
  }
  return <Dialog title="搜索或提出研究问题" onClose={close}>
    <input className="fa-search" autoFocus placeholder="输入公司、代码或完整问题" role="combobox"
      aria-label="全局搜索与提问" aria-expanded aria-autocomplete="list" aria-controls="fa-options"
      aria-activedescendant={index >= 0 ? "fa-option-" + index : undefined}
      value={input} onCompositionStart={() => setComposing(true)} onCompositionEnd={() => setComposing(false)}
      onChange={e => { setInput(e.target.value); setIndex(-1); }}
      onKeyDown={e => {
        if (composing || e.nativeEvent.isComposing || e.keyCode === 229) return;
        if (e.key === "Enter") { e.preventDefault(); choose(choices[index] ?? input); }
        if (choices.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
          e.preventDefault();
          setIndex(e.key === "ArrowDown" ? (index + 1) % choices.length : index <= 0 ? choices.length - 1 : index - 1);
        }
      }}/>
    <div role="listbox" id="fa-options" aria-label="快捷研究">
      {choices.map((item,i) => <button key={item} id={"fa-option-" + i} role="option"
        aria-selected={index === i} onClick={() => choose(item)}>
        {item.startsWith("远川") && <Badge>合成示例</Badge>} {item}
      </button>)}
    </div>
    <Button variant="default" disabled={!input.trim()} onClick={() => choose(input)}>进入研究确认</Button>
  </Dialog>;
}

type Props = {
  data: Bootstrap | undefined; dark: boolean; toggle: () => void; logout?: (() => void) | undefined;
  active: string; navigate: (view: Destination) => void; ask: Ask;
};
export function Terminal({data, dark, toggle, logout, active, navigate, ask}: Props) {
  const [collapsed, collapse] = useState(false);
  const [drawer, showDrawer] = useState(false);
  const [search, showSearch] = useState(false);
  useEffect(() => {
    if (!data) return;
    function shortcut(event: KeyboardEvent) {
      if (!event.isComposing && (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        showDrawer(false);
        showSearch(true);
      }
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, [data]);
  function nav(compact: boolean) {
    return <nav aria-label="主要导航" className="fa-nav">
      {entries.map(([id, label, Icon]) => {
        const button = <button key={id} aria-label={label} aria-current={active === id ? "page" : undefined}
          onClick={() => {showDrawer(false); navigate(id);}}>
          <Icon size={18}/>{!compact && label}
          {!compact && id === "tracking" && !!data?.due_hypothesis_count && <Badge>{data.due_hypothesis_count}</Badge>}
          {!compact && active === id && <span className="fa-dot"/>}
        </button>;
        return compact ? <Tooltip key={id} label={label}>{button}</Tooltip> : button;
      })}
      <Separator/>
      <a href="#history" aria-label="历史" onClick={() => showDrawer(false)}><History size={18}/>{!compact && "历史"}</a>
      <a href="#settings" aria-label="设置与工具" onClick={() => showDrawer(false)}><Settings size={18}/>{!compact && "设置与工具"}</a>
    </nav>;
  }
  return <>
    <header className="wb-header fa-header">
      {data && <Button className="fa-mobile" aria-label="打开导航" variant="ghost" onClick={() => showDrawer(true)}><Menu/></Button>}
      <a className="wb-brand" href="#new" aria-label="财经Agent 新研究"><ChartNoAxesCombined size={26}/>财经Agent</a>
      {data && <Button className="fa-command" aria-label="搜索或提问" onClick={() => showSearch(true)}>
        <Search size={17}/><span>搜索公司、代码或提问</span><kbd>⌘ / Ctrl K</kbd>
      </Button>}
      <div id="fa-context"/>
      <div className="row wb-account">
        {data && <a href="#settings">{data.display_name}</a>}
        <Button variant="ghost" aria-label={dark ? "浅色纸张模式" : "深色模式"} onClick={toggle}>
          {dark ? <Sun size={19}/> : <Moon size={19}/>}
        </Button>
      </div>
      {data && logout && <Button variant="ghost" aria-label="退出登录" onClick={logout}><LogOut size={18}/></Button>}
    </header>
    {data && <>
      <aside className="fa-sidebar" data-compact={collapsed}>
        <div className="row wb-between">{!collapsed && <strong>财经Agent</strong>}
          <Button variant="ghost" aria-label={collapsed ? "展开导航" : "收起导航"} onClick={() => collapse(!collapsed)}>
            {collapsed ? <PanelLeftOpen size={18}/> : <PanelLeftClose size={18}/>}
          </Button>
        </div>{nav(collapsed)}
      </aside>
      {drawer && <Sheet title="财经Agent" onClose={() => showDrawer(false)}>{nav(false)}</Sheet>}
      {search && <Command ask={ask} close={() => showSearch(false)}/>}
    </>}
  </>;
}
