import { useEffect, useRef, type ComponentProps, type ReactNode, type Ref } from "react";
import { cn } from "@/lib/utils";
import type { SoundSource } from "./level";
import { SoundSign, type SoundSignHandle } from "./SoundSign";
import type { Sign } from "./types";

interface StageProps extends ComponentProps<"section"> {
  sign: Sign;
  /** Controls that lie on top of the sign. */
  panel?: ReactNode;
  size?: "compact";
  voice?: SoundSource;
  others?: SoundSource;
  listening?: boolean;
  progress?: number | null;
  /** Describes the sign while it shows a live level. */
  signLabel?: string;
  signRef?: Ref<SoundSignHandle>;
}

/** The opening of every section: its sign on the left, the next step on the
 * right. The pointer plays the strings wherever it crosses them. */
export function Stage({
  sign,
  panel,
  size,
  voice,
  others,
  listening,
  progress,
  signLabel,
  signRef,
  className,
  children,
  ...props
}: StageProps) {
  const own = useRef<SoundSignHandle>(null);
  // One quiet strike when the section or its sign appears.
  useEffect(() => own.current?.burst(3.5), [sign]);
  return (
    <div className="stage-host">
      <section {...props} className={cn("stage", className)} data-size={size} data-strings>
        <div className="stage-art">
          <SoundSign
            ref={(handle) => {
              own.current = handle;
              if (typeof signRef === "function") signRef(handle);
              else if (signRef) signRef.current = handle;
            }}
            sign={sign}
            voice={voice}
            others={others}
            listening={listening}
            progress={progress}
            label={signLabel}
          />
          {panel}
        </div>
        <div className="stage-body">{children}</div>
      </section>
    </div>
  );
}
