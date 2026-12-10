import { create } from 'zustand';

export interface RepoExplorerSelectionState {
  activeFile: string;
  openTabs: string[];
  expandedFolders: Record<string, boolean>;
}

interface ExplorerStoreState {
  byRepo: Record<string, RepoExplorerSelectionState>;
  getRepoState: (repoId: string) => RepoExplorerSelectionState;
  setRepoState: (
    repoId: string,
    updater:
      | Partial<RepoExplorerSelectionState>
      | ((prev: RepoExplorerSelectionState) => RepoExplorerSelectionState)
  ) => void;
  clearRepoState: (repoId: string) => void;
}

const EMPTY_REPO_STATE: RepoExplorerSelectionState = {
  activeFile: '',
  openTabs: [],
  expandedFolders: {},
};

export const useExplorerStore = create<ExplorerStoreState>((set, get) => ({
  byRepo: {},
  getRepoState: (repoId: string) => get().byRepo[repoId] ?? EMPTY_REPO_STATE,
  setRepoState: (repoId, updater) =>
    set((state) => {
      const prev = state.byRepo[repoId] ?? EMPTY_REPO_STATE;
      const next =
        typeof updater === 'function' ? updater(prev) : { ...prev, ...updater };
      return {
        byRepo: {
          ...state.byRepo,
          [repoId]: next,
        },
      };
    }),
  clearRepoState: (repoId: string) =>
    set((state) => {
      if (!(repoId in state.byRepo)) return state;
      const copy = { ...state.byRepo };
      delete copy[repoId];
      return { byRepo: copy };
    }),
}));
