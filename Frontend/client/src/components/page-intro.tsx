import type { ReactNode } from "react";

interface PageIntroProps {
  title: string;
  titleAccessory?: ReactNode;
  actions?: ReactNode;
  bottomContent?: ReactNode;
}

export function PageIntro({ title, titleAccessory, actions, bottomContent }: PageIntroProps) {
  return (
    <header data-page-intro="true" className="page-intro">
      <div className="flex min-w-0 flex-wrap items-center justify-between gap-x-4 gap-y-3">
        <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2">
          <h1 className="font-heading text-foreground">{title}</h1>
          {titleAccessory}
        </div>
        {actions && <div className="flex min-w-0 flex-wrap items-center gap-2">{actions}</div>}
      </div>
      {bottomContent && <div className="page-intro__bottom">{bottomContent}</div>}
    </header>
  );
}
