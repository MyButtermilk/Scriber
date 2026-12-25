import { useLayoutEffect, useRef, type ReactNode } from "react";

interface ErrorShakeProps {
  trigger: unknown;
  children: ReactNode;
}

function motionDuration(name: string, fallback: number): number {
  const value = Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue(name));
  return Number.isFinite(value) ? value : fallback;
}

export function ErrorShake({ trigger, children }: ErrorShakeProps) {
  const inputRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    input.classList.remove("is-shaking");
    void input.offsetWidth;
    input.classList.add("is-shaking");
    const shakeDuration = motionDuration("--shake-dur-a", 80) * 2 + motionDuration("--shake-dur-b", 60) * 2;
    const timer = window.setTimeout(() => input.classList.remove("is-shaking"), shakeDuration + 20);
    return () => {
      window.clearTimeout(timer);
      input.classList.remove("is-shaking");
    };
  }, [trigger]);

  return (
    <div className="t-input-wrap is-error">
      <div ref={inputRef} className="t-input is-error">
        {children}
      </div>
    </div>
  );
}
