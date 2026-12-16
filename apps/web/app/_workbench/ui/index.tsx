"use client";

// Local shadcn/ui composition. MIT, Copyright (c) 2023 shadcn.
import * as Modal from "@radix-ui/react-dialog";
import * as Scroll from "@radix-ui/react-scroll-area";
import * as Rule from "@radix-ui/react-separator";
import * as Tip from "@radix-ui/react-tooltip";
import * as Tab from "@radix-ui/react-tabs";
import * as Choice from "@radix-ui/react-select";
import * as Pop from "@radix-ui/react-popover";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { clsx, type ClassValue } from "clsx";
import { ChevronDown, X } from "lucide-react";
import type { ComponentProps, ReactElement, ReactNode } from "react";
import { twMerge } from "tailwind-merge";

const cn = (...values: ClassValue[]) => twMerge(clsx(values));
const variants = cva("fa-button fa:inline-flex fa:items-center fa:justify-center", {
  variants: { variant: { default: "primary", ghost: "quiet", outline: "fa-outline" } },
  defaultVariants: {variant: "outline"},
});
export function Button({ asChild, className, variant, ...props }: ComponentProps<"button"> &
  VariantProps<typeof variants> & {asChild?: boolean}) {
  const Element = asChild ? Slot : "button";
  return <Element className={cn(variants({variant}), className)} {...props}/>;
}
export function Card({className, ...props}: ComponentProps<"section">) {
  return <section className={cn("fa-card fa:min-w-0", className)} {...props}/>;
}
export function Badge({className, ...props}: ComponentProps<"span">) {
  return <span className={cn("fa-badge fa:inline-flex fa:items-center",className)} {...props}/>;
}
export function Separator() { return <Rule.Root className="fa-rule"/>; }
export function Skeleton() { return <div className="fa-skeleton" role="status">正在读取快照…</div>; }
export function ScrollArea({children}: {children: ReactNode}) {
  return <Scroll.Root className="fa-scroll"><Scroll.Viewport>{children}</Scroll.Viewport>
    <Scroll.Scrollbar orientation="horizontal"><Scroll.Thumb className="fa-thumb"/></Scroll.Scrollbar>
  </Scroll.Root>;
}
export function Tooltip({children, label}: {children: ReactElement; label: string}) {
  return <Tip.Provider><Tip.Root><Tip.Trigger asChild>{children}</Tip.Trigger>
    <Tip.Content className="fa-float" side="right">{label}</Tip.Content></Tip.Root></Tip.Provider>;
}
export function Popover({trigger, children}: {trigger: ReactElement; children: ReactNode}) {
  return <Pop.Root><Pop.Trigger asChild>{trigger}</Pop.Trigger>
    <Pop.Content className="fa-float" align="end">{children}</Pop.Content></Pop.Root>;
}
type DialogProps = {title: string; onClose: () => void; children: ReactNode; sheet?: boolean};
export function Dialog({title, onClose, children, sheet}: DialogProps) {
  return <Modal.Root open onOpenChange={open => { if (!open) onClose(); }}>
    <Modal.Overlay className="fa-overlay"/>
    <Modal.Content className={sheet ? "fa-sheet" : "fa-dialog"} aria-describedby={undefined}>
      <div className="row wb-between"><Modal.Title>{title}</Modal.Title>
        <Modal.Close asChild><Button aria-label="关闭窗口" variant="ghost"><X size={18}/></Button></Modal.Close>
      </div>{children}
    </Modal.Content>
  </Modal.Root>;
}
export function Sheet(props: DialogProps) { return <Dialog {...props} sheet/>; }
type Options<T extends string> = {label: string; value: T; options: Record<T,string>; onChange: (value:T)=>void};
export function Tabs<T extends string>({label, value, options, onChange}: Options<T>) {
  return <Tab.Root value={value} onValueChange={v => onChange(v as T)}>
    <Tab.List aria-label={label} className="fa-tabs">{Object.keys(options).map(key =>
      <Tab.Trigger key={key} value={key}>{options[key as T]}</Tab.Trigger>)}</Tab.List>
  </Tab.Root>;
}
export function Select<T extends string>({label, value, options, onChange}: Options<T>) {
  return <Choice.Root value={value} onValueChange={v => onChange(v as T)}>
    <Choice.Trigger aria-label={label}><Choice.Value/><ChevronDown size={14}/></Choice.Trigger>
    <Choice.Content className="fa-float" position="popper"><Choice.Viewport>
      {Object.keys(options).map(key => <Choice.Item value={key} key={key}>
        <Choice.ItemText>{options[key as T]}</Choice.ItemText></Choice.Item>)}
    </Choice.Viewport></Choice.Content>
  </Choice.Root>;
}
