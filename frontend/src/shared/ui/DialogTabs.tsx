import { useEffect, useRef } from "react";
import type { ComponentType } from "react";

import { useHorizontalWheelScroll } from "@shared/lib/use-horizontal-wheel-scroll";
import { ActivePill } from "@shared/ui/ActivePill";
import { TAB_HOVER_CLASS } from "@shared/ui/classes";

export interface DialogTabItem<T extends string> {
  key: T;
  label: string;
  icon: ComponentType<{ className?: string }>;
}

export function DialogTabs<T extends string>({
  items,
  activeKey,
  onSelect,
}: {
  items: DialogTabItem<T>[];
  activeKey: T;
  onSelect: (key: T) => void;
}) {
  const wheelRef = useHorizontalWheelScroll<HTMLDivElement>();
  const stripRef = useRef<HTMLDivElement | null>(null);

  // scrolls the strip only, and only as far as a clipped active tab needs: a visible one leaves it still
  useEffect(() => {
    const strip = stripRef.current;
    const active = strip?.querySelector<HTMLElement>('[aria-selected="true"]');
    if (!strip || !active) return;
    const start = active.offsetLeft;
    const end = start + active.offsetWidth;
    if (start < strip.scrollLeft) strip.scrollTo({ left: start, behavior: "smooth" });
    else if (end > strip.scrollLeft + strip.clientWidth)
      strip.scrollTo({ left: end - strip.clientWidth, behavior: "smooth" });
  }, [activeKey]);

  // same shape as TabBar: the pill stays put, the tabs scroll inside it
  return (
    <div className="flex rounded-full border border-glass-border bg-white/[0.03] p-1 backdrop-blur-md">
      <div
        ref={(el) => {
          stripRef.current = el;
          wheelRef(el);
        }}
        className="no-scrollbar relative isolate flex min-w-0 flex-1 gap-1 overflow-x-auto rounded-full"
      >
        <ActivePill activeIndex={items.findIndex((item) => item.key === activeKey)} />
        {items.map((item) => {
          const isActive = activeKey === item.key;
          return (
            <button
              key={item.key}
              type="button"
              data-tab
              aria-selected={isActive}
              onClick={() => onSelect(item.key)}
              // flex-1 without min-w-0: equal widths while they fit, never narrower than the label
              className="group relative flex-1 rounded-full text-sm font-medium"
            >
              {!isActive && <span className={TAB_HOVER_CLASS} />}
              <span
                className={`relative z-10 flex h-[30px] items-center justify-center gap-1.5 whitespace-nowrap px-3.5 transition-colors ${
                  isActive ? "text-primary" : "text-foreground"
                }`}
              >
                <item.icon className="size-4 shrink-0" />
                {item.label}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
