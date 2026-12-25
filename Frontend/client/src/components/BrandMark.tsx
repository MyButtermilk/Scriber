import { cn } from "@/lib/utils";

interface BrandMarkProps {
  className?: string;
}

export function BrandMark({ className }: BrandMarkProps) {
  return (
    <span className={cn("inline-flex shrink-0 items-center justify-center", className)} aria-hidden="true">
      <img
        src="/favicon.svg"
        alt=""
        className="h-[85%] w-[85%] object-contain dark:invert dark:hue-rotate-180 dark:brightness-110"
        draggable={false}
      />
    </span>
  );
}
