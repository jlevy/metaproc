type MetabrowserPerf = {
  measure<T>(name: string, fn: () => T, metadata?: Record<string, unknown>): T;
  measureAsync<T>(
    name: string,
    fn: () => Promise<T>,
    metadata?: Record<string, unknown>,
  ): Promise<T>;
};

type MetabrowserRenderer = (
  container: HTMLElement,
  context: object,
  options?: object,
) => unknown;

/** Served-root-relative path, `/` separators, no leading slash; empty selects the root. */
type MetabrowserNavigationTarget = {
  fragment?: string;
  path: string;
  query?: string;
};

type MetabrowserSdk = {
  builtins: {
    agentLog?: {
      renderLog: MetabrowserRenderer;
      renderRaw: MetabrowserRenderer;
      disposeLog?: (container?: HTMLElement) => void;
    };
    markdown?: {
      /** `renderRendered` before Metabrowser 0.9. */
      mountRendered: MetabrowserRenderer;
      renderSource: MetabrowserRenderer;
    };
  };
  escapeHtml(value: unknown): string;
  fetchPluginData(
    plugin: string,
    endpoint: string,
    parameters: Record<string, unknown>,
  ): Promise<unknown>;
  formatSize(value: number): string;
  /** Load a host on-demand bundle, such as "chart", before touching its globals. */
  ensureAsset(name: string): Promise<void>;
  /** Load plugins that declare support for a kind before borrowing their renderers. */
  ensureKindAssets(kind: string): Promise<void>;
  /**
   * Browser SDK 0.2 replaced `openPath` and the `metabrowser:open-path` event with this
   * namespace, and removed both with no shim.
   */
  navigation: {
    current(): MetabrowserNavigationTarget | null;
    href(target: MetabrowserNavigationTarget): string;
    open(target: MetabrowserNavigationTarget, options?: { viewId?: string }): Promise<void>;
  };
  perf: MetabrowserPerf;
  plugins?: {
    load(name: string): Promise<{
      mountRendered?: MetabrowserRenderer;
      renderSource?: MetabrowserRenderer;
      loadLogRenderers?: () => Promise<{
        renderLog?: MetabrowserRenderer;
        renderRaw?: MetabrowserRenderer;
        disposeLog?: (container?: HTMLElement) => void;
      }>;
    }>;
  };
  registerView(
    kind: string,
    view: string,
    spec: { dispose?: (container: HTMLElement) => void; render: CallableFunction },
  ): void;
  render(template: string, values: object): string;
  wrapWithCopy(html: string): string;
};

type MetabrowserIconRegistry = {
  [name: string]: string | CallableFunction | undefined;
  toggle?: string;
  withClass?(name: string, className: string): string;
};

type MetaprocVisualizationRuntime = Record<string, unknown> & {
  renderViz(container: HTMLElement, visualization: unknown, options: object): Promise<void>;
};

type MetaprocVizData = {
  viz?: {
    header?: { name?: string };
    nodes?: Array<{
      id?: string;
      kind?: string;
      label?: string;
      step?: { mode?: string; description?: string };
    }>;
  };
};

type MetaprocDomainViewRuntime = {
  [name: string]: CallableFunction;
  clearPluginDataRequests(): void;
  currentRunDirQuery(): string;
  disposeCharts(container: HTMLElement): void;
  loadCharts(container: HTMLElement, path: string, isCurrent: () => boolean): Promise<void>;
  loadDataFlow(container: HTMLElement, path: string, isCurrent: () => boolean): Promise<void>;
  loadStats(container: HTMLElement, path: string, isCurrent: () => boolean): Promise<void>;
  loadVisual(container: HTMLElement, path: string, isCurrent: () => boolean): Promise<void>;
  loadVizModel(path: string, runDir?: string): Promise<MetaprocVizData>;
  renderResourceReportPayload(payload: unknown, metricKey: string): string;
  renderResourceTreemapPayload(payload: unknown, metricKey: string): string;
  setCurrentResourceReportPayload(payload: unknown, path: string): unknown;
};

declare global {
  interface Window {
    ELK?: new () => {
      layout(input: object): Promise<unknown>;
    };
    MetabrowserCharts?: {
      dispose(container: HTMLElement): void;
      renderPayload(container: HTMLElement, chartData: unknown): unknown;
    };
    MetabrowserFileTypes?: {
      classFor(path: string): string;
    };
    MetabrowserIcons?: MetabrowserIconRegistry;
    MetabrowserTooltip?: {
      hide(): void;
      show(html: string, anchor: Element): void;
    };
    MetaprocDomainViews: MetaprocDomainViewRuntime;
    MetaprocResourceSelection?: {
      get(): string | null;
      set(nodeId: string | null, sourceTag: string): void;
      subscribe(callback: CallableFunction): () => void;
    };
    MetaprocViz: MetaprocVisualizationRuntime;
    metabrowser: MetabrowserSdk;
  }
}

export {};
