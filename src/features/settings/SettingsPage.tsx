import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  FolderGit2,
  GitBranch,
  Github,
  Globe,
  Loader2,
  Lock,
  LogOut,
  Moon,
  RefreshCw,
  Save,
  Search,
  Settings2,
  ShieldCheck,
  Sun,
  Trash2,
  Unplug,
  User,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { ConfirmDialog } from "@/components/common/ConfirmDialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { cn } from "@/lib/utils";
import { apiFetch } from "@/services/api/client";
import { useAuthStore } from "@/stores/auth.store";
import { useSettingsStore } from "@/stores/settings.store";
import { useThemeStore } from "@/stores/theme.store";
import { formatRelativeTime, isValidEmail } from "@/utils/formatters";

interface BackendUserProfile {
  id: string;
  full_name: string;
  email: string;
  created_at?: string;
}

interface GitHubAuthorizedRepo {
  id: string;
  github_repo_id: string;
  owner: string;
  name: string;
  full_name: string;
  html_url: string;
  default_branch: string;
  is_private: boolean;
  synced_at: string;
}

interface GitHubStatus {
  is_connected: boolean;
  auth_type?: string | null;
  connection_status:
    | "connected"
    | "revoked"
    | "suspended"
    | "disconnected"
    | "error"
    | string;
  github_username?: string | null;
  account_type?: string | null;
  account_avatar_url?: string | null;
  installation_id?: string | null;
  repository_selection?: string | null;
  scope?: string | null;
  connected_at?: string | null;
  last_synced_at?: string | null;
  last_error?: string | null;
  authorized_repos_count: number;
  authorized_repositories: GitHubAuthorizedRepo[];
  manage_installation_url?: string | null;
  app_configured: boolean;
  app_config_error?: string | null;
}

interface BackendUsageSummary {
  user_id: string;
  period_month: string;
  limits: {
    max_repositories: number;
    max_repository_size_bytes: number;
    max_snapshot_size_bytes: number;
    max_monthly_ingestions: number;
    max_storage_bytes: number;
    allocated_storage_bytes?: number;
    max_concurrent_jobs: number;
  };
  usage: {
    repository_count: number;
    snapshot_count: number;
    stored_bytes: number;
    reserved_bytes?: number;
    storage_usage_percent?: number;
    storage_limit_reached?: boolean;
    ingestion_operations: number;
    successful_ingestions: number;
    failed_ingestions: number;
    active_jobs: number;
  };
  remaining: {
    repositories: number;
    storage_bytes: number;
    monthly_ingestions: number;
    concurrent_jobs: number;
  };
  last_reconciled_at?: string | null;
}

function formatBytes(bytes: number): string {
  if (bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 10 || idx === 0 ? val.toFixed(0) : val.toFixed(1)} ${units[idx]}`;
}

function getInitials(fullName: string): string {
  const parts = fullName.trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return "RM";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
}

export function SettingsPage() {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const { theme, setTheme } = useThemeStore();
  const { user: authUser, logout, updateUser } = useAuthStore();
  const { settings, updateProfile, updatePreferences } = useSettingsStore();

  const [name, setName] = useState(
    authUser?.name || settings.profile.name || "",
  );
  const [email, setEmail] = useState(
    authUser?.email || settings.profile.email || "",
  );
  const [profileError, setProfileError] = useState<string | null>(null);
  const [repoSearch, setRepoSearch] = useState("");
  const [callbackError, setCallbackError] = useState<string | null>(null);
  const [disconnectGitHubOpen, setDisconnectGitHubOpen] = useState(false);
  const [deleteAccountOpen, setDeleteAccountOpen] = useState(false);
  const callbackHandledRef = useRef(false);

  const profileQuery = useQuery<BackendUserProfile>({
    queryKey: ["user-profile"],
    queryFn: async () => {
      const res = await apiFetch("/users/me");
      if (!res.ok) {
        throw new Error("Unable to load user profile");
      }
      return res.json();
    },
  });

  useEffect(() => {
    if (profileQuery.data) {
      setName(profileQuery.data.full_name || "");
      setEmail(profileQuery.data.email || "");
      if (
        authUser &&
        (authUser.name !== profileQuery.data.full_name ||
          authUser.email !== profileQuery.data.email)
      ) {
        updateUser({
          name: profileQuery.data.full_name,
          email: profileQuery.data.email,
        });
      }
    }
  }, [profileQuery.data, authUser, updateUser]);

  const githubStatusQuery = useQuery<GitHubStatus>({
    queryKey: ["github-connection-status"],
    queryFn: async () => {
      const res = await apiFetch("/auth/github/status");
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(
          err?.detail ||
            err?.error?.message ||
            "Unable to verify GitHub connection status.",
        );
      }
      return res.json();
    },
  });

  const usageQuery = useQuery<BackendUsageSummary>({
    queryKey: ["user-usage-summary"],
    queryFn: async () => {
      const res = await apiFetch("/users/me/usage");
      if (!res.ok) {
        throw new Error("Unable to load usage summary");
      }
      return res.json();
    },
  });

  const completeAppCallbackMutation = useMutation({
    mutationFn: async (payload: {
      installation_id: string;
      state?: string | null;
      setup_action?: string | null;
    }) => {
      const res = await apiFetch("/auth/github/app/callback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(
          err?.detail ||
            err?.error?.message ||
            "Failed to complete GitHub App installation.",
        );
      }
      return res.json() as Promise<GitHubStatus>;
    },
    onSuccess: (status) => {
      setCallbackError(null);
      queryClient.setQueryData(["github-connection-status"], status);
      queryClient.invalidateQueries({ queryKey: ["repository-updates"] });
      toast.success(
        `GitHub connected as @${status.github_username || "github-account"} (${status.authorized_repos_count} repositories synced).`,
      );
    },
    onError: (err) => {
      const msg =
        err instanceof Error
          ? err.message
          : "Could not complete GitHub App connection.";
      setCallbackError(msg);
      toast.error(msg);
    },
  });

  useEffect(() => {
    const installationId = searchParams.get("installation_id");
    const state = searchParams.get("state");
    const setupAction = searchParams.get("setup_action");

    if (!installationId || callbackHandledRef.current) {
      return;
    }

    callbackHandledRef.current = true;

    if (!state && setupAction !== "update") {
      const msg =
        "GitHub redirect is missing installation verification state. Click Connect GitHub below to authorize securely.";
      setCallbackError(msg);
      toast.error(msg);
      setSearchParams({}, { replace: true });
      return;
    }

    completeAppCallbackMutation.mutate(
      {
        installation_id: installationId,
        state: state || undefined,
        setup_action: setupAction,
      },
      {
        onSettled: () => {
          setSearchParams({}, { replace: true });
        },
      },
    );
  }, [searchParams, setSearchParams]);

  const saveProfileMutation = useMutation({
    mutationFn: async (payload: { full_name: string; email: string }) => {
      const res = await apiFetch("/users/me", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(
          err?.detail || err?.error?.message || "Failed to update profile",
        );
      }
      return res.json() as Promise<BackendUserProfile>;
    },
    onSuccess: (updated) => {
      updateProfile({ name: updated.full_name, email: updated.email });
      updateUser({ name: updated.full_name, email: updated.email });
      queryClient.setQueryData(["user-profile"], updated);
      toast.success("Profile updated.");
    },
    onError: (err) => {
      toast.error(
        err instanceof Error ? err.message : "Unable to save profile.",
      );
    },
  });

  const connectGitHubMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch("/auth/github/connect");
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(
          err?.detail ||
            err?.error?.message ||
            "GitHub App is not configured on this server.",
        );
      }
      return res.json() as Promise<{
        authorization_url: string;
        mode?: string;
      }>;
    },
    onSuccess: (data) => {
      if (data.authorization_url.includes("client_id=repomind-dev-client")) {
        toast.error(
          "GitHub App is not configured on this server yet. Set GITHUB_APP_ID, GITHUB_APP_SLUG, and GITHUB_PRIVATE_KEY in the backend environment.",
        );
        return;
      }
      if (data.authorization_url) {
        window.location.href = data.authorization_url;
      }
    },
    onError: (err) => {
      toast.error(
        err instanceof Error
          ? err.message
          : "Could not initiate GitHub App installation.",
      );
    },
  });

  const syncGitHubMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch("/auth/github/sync", { method: "POST" });
      if (!res.ok) {
        const err = await res.json().catch(() => null);
        throw new Error(
          err?.detail ||
            err?.error?.message ||
            "Failed to synchronize GitHub repositories.",
        );
      }
      return res.json() as Promise<GitHubStatus>;
    },
    onSuccess: (status) => {
      queryClient.setQueryData(["github-connection-status"], status);
      queryClient.invalidateQueries({ queryKey: ["repository-updates"] });
      toast.success(
        `Synchronized ${status.authorized_repos_count} authorized repositories.`,
      );
    },
    onError: (err) => {
      queryClient.invalidateQueries({ queryKey: ["github-connection-status"] });
      toast.error(
        err instanceof Error
          ? err.message
          : "Could not synchronize GitHub installation.",
      );
    },
  });

  const disconnectGitHubMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch("/auth/github/disconnect", {
        method: "DELETE",
      });
      if (!res.ok) {
        throw new Error("Failed to disconnect GitHub");
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["github-connection-status"] });
      queryClient.invalidateQueries({ queryKey: ["repository-updates"] });
      toast.success("GitHub integration disconnected.");
    },
    onError: (err) => {
      toast.error(
        err instanceof Error ? err.message : "Unable to disconnect GitHub.",
      );
    },
  });

  const deleteAccountMutation = useMutation({
    mutationFn: async () => {
      const res = await apiFetch("/users/me", { method: "DELETE" });
      if (!res.ok) {
        throw new Error("Failed to delete account");
      }
    },
    onSuccess: async () => {
      await logout();
      toast.success("Account deleted.");
      navigate("/");
    },
    onError: (err) => {
      toast.error(
        err instanceof Error ? err.message : "Unable to delete account.",
      );
    },
  });

  const handleSaveProfile = (e: React.FormEvent) => {
    e.preventDefault();
    setProfileError(null);
    if (name.trim().length < 2) {
      setProfileError("Name must be at least 2 characters.");
      return;
    }
    if (!isValidEmail(email)) {
      setProfileError("Enter a valid email address.");
      return;
    }
    saveProfileMutation.mutate({ full_name: name.trim(), email: email.trim() });
  };

  const ghStatus = githubStatusQuery.data;
  const authorizedRepos = ghStatus?.authorized_repositories ?? [];
  const filteredAuthorizedRepos = useMemo(() => {
    const q = repoSearch.trim().toLowerCase();
    if (!q) return authorizedRepos;
    return authorizedRepos.filter(
      (repo) =>
        repo.full_name.toLowerCase().includes(q) ||
        repo.default_branch.toLowerCase().includes(q),
    );
  }, [authorizedRepos, repoSearch]);

  const isRevokedOrSuspended =
    ghStatus?.connection_status === "revoked" ||
    ghStatus?.connection_status === "suspended";

  const statusBadge = (() => {
    if (completeAppCallbackMutation.isPending) {
      return {
        label: "Connecting...",
        classes: "border-primary/30 bg-primary/10 text-primary",
      };
    }
    if (isRevokedOrSuspended) {
      return {
        label:
          ghStatus?.connection_status === "suspended"
            ? "Suspended"
            : "Access Revoked",
        classes:
          "border-destructive/40 bg-destructive/10 text-destructive",
      };
    }
    if (ghStatus?.is_connected) {
      return {
        label: "Connected",
        classes:
          "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400",
      };
    }
    return {
      label: "Not Connected",
      classes: "border-border bg-muted text-muted-foreground",
    };
  })();

  return (
    <div className="space-y-6">
      <div>
        <h1 className="font-heading text-2xl font-bold tracking-tight">
          Settings
        </h1>
        <p className="text-sm text-muted-foreground">
          Manage your account profile, GitHub App integration, appearance, and
          repository defaults.
        </p>
      </div>

      <div className="grid grid-cols-1 gap-6 lg:grid-cols-12">
        {/* Left Column */}
        <div className="space-y-6 lg:col-span-6">
          {/* Profile */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <User className="size-4 text-primary" />
                Account Profile
              </CardTitle>
              <CardDescription>
                Update your RepoMind account name and email
              </CardDescription>
            </CardHeader>
            <CardContent>
              <form onSubmit={handleSaveProfile} className="space-y-4">
                <div className="flex items-center gap-3.5 pb-1">
                  <div className="flex size-12 items-center justify-center rounded-lg bg-primary/15 text-base font-bold text-primary">
                    {getInitials(name || email)}
                  </div>
                  <div className="text-xs text-muted-foreground min-w-0">
                    <p className="font-medium text-foreground truncate">
                      {name || "RepoMind User"}
                    </p>
                    <p className="truncate">{email}</p>
                  </div>
                </div>

                {profileError && (
                  <p role="alert" className="text-xs text-destructive">
                    {profileError}
                  </p>
                )}

                <div className="space-y-1.5">
                  <Label htmlFor="settings-name">Full Name</Label>
                  <Input
                    id="settings-name"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    disabled={profileQuery.isLoading}
                  />
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="settings-email">Email</Label>
                  <Input
                    id="settings-email"
                    type="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    disabled={profileQuery.isLoading}
                  />
                </div>

                <Button
                  type="submit"
                  size="sm"
                  disabled={
                    saveProfileMutation.isPending || profileQuery.isLoading
                  }
                >
                  {saveProfileMutation.isPending ? (
                    <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                  ) : (
                    <Save className="mr-1.5 size-3.5" />
                  )}
                  Save Profile
                </Button>
              </form>
            </CardContent>
          </Card>

          {/* Appearance */}
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Appearance</CardTitle>
              <CardDescription>
                Choose your preferred interface theme
              </CardDescription>
            </CardHeader>
            <CardContent className="grid grid-cols-2 gap-3">
              <button
                type="button"
                onClick={() => setTheme("dark")}
                className={cn(
                  "flex flex-col items-start gap-2 rounded-lg border p-4 text-left transition-colors",
                  theme === "dark"
                    ? "border-primary bg-accent/40"
                    : "border-border hover:bg-muted/40",
                )}
              >
                <div className="flex w-full items-center justify-between">
                  <Moon className="size-4 text-primary" />
                  {theme === "dark" && (
                    <CheckCircle2 className="size-4 text-primary" />
                  )}
                </div>
                <div>
                  <p className="text-sm font-semibold">Dark Theme</p>
                  <p className="text-xs text-muted-foreground">
                    Charcoal surfaces with indigo highlights
                  </p>
                </div>
              </button>

              <button
                type="button"
                onClick={() => setTheme("light")}
                className={cn(
                  "flex flex-col items-start gap-2 rounded-lg border p-4 text-left transition-colors",
                  theme === "light"
                    ? "border-primary bg-accent/40"
                    : "border-border hover:bg-muted/40",
                )}
              >
                <div className="flex w-full items-center justify-between">
                  <Sun className="size-4 text-primary" />
                  {theme === "light" && (
                    <CheckCircle2 className="size-4 text-primary" />
                  )}
                </div>
                <div>
                  <p className="text-sm font-semibold">Light Theme</p>
                  <p className="text-xs text-muted-foreground">
                    Crisp off-white canvas with high contrast
                  </p>
                </div>
              </button>
            </CardContent>
          </Card>

          {/* Account & Session */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <ShieldCheck className="size-4 text-primary" />
                Account & Session
              </CardTitle>
              <CardDescription>
                Manage your active session or permanently delete your account
              </CardDescription>
            </CardHeader>
            <CardContent className="flex flex-wrap items-center justify-between gap-3">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={async () => {
                  await logout();
                  navigate("/login");
                }}
              >
                <LogOut className="mr-1.5 size-3.5" />
                Sign Out
              </Button>

              <Button
                type="button"
                variant="destructive"
                size="sm"
                onClick={() => setDeleteAccountOpen(true)}
                disabled={deleteAccountMutation.isPending}
              >
                <Trash2 className="mr-1.5 size-3.5" />
                Delete Account
              </Button>
            </CardContent>
          </Card>
        </div>

        {/* Right Column */}
        <div className="space-y-6 lg:col-span-6">
          {/* GitHub App Integration */}
          <Card>
            <CardHeader>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="flex items-center gap-2 text-base">
                  <Github className="size-4 text-primary" />
                  GitHub Integration
                </CardTitle>
                <Badge
                  variant="outline"
                  className={cn("text-[11px] font-medium", statusBadge.classes)}
                >
                  {statusBadge.label}
                </Badge>
              </div>
              <CardDescription>
                Install the RepoMind GitHub App for secure, short-lived access
                to your public and private repositories, commit history, and
                diffs.
              </CardDescription>
            </CardHeader>

            <CardContent className="space-y-4">
              {completeAppCallbackMutation.isPending && (
                <div className="flex items-center gap-2 rounded-lg border border-primary/30 bg-primary/5 px-3.5 py-2.5 text-xs text-primary">
                  <Loader2 className="size-4 animate-spin shrink-0" />
                  <span>
                    Completing GitHub App installation and synchronizing
                    authorized repositories...
                  </span>
                </div>
              )}

              {(isRevokedOrSuspended ||
                callbackError ||
                ghStatus?.last_error ||
                ghStatus?.app_config_error ||
                githubStatusQuery.isError) && (
                <div
                  role="alert"
                  className="flex flex-col gap-2.5 rounded-lg border border-destructive/40 bg-destructive/10 p-3.5 text-xs text-destructive"
                >
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="size-4 shrink-0 mt-0.5" />
                    <div className="space-y-0.5">
                      <p className="font-semibold">
                        GitHub access needs attention
                      </p>
                      <p className="text-destructive/90">
                        {callbackError ||
                          ghStatus?.app_config_error ||
                          ghStatus?.last_error ||
                          (githubStatusQuery.error instanceof Error
                            ? githubStatusQuery.error.message
                            : null) ||
                          "Your GitHub App installation was revoked or suspended. Reconnect GitHub to restore private repository and commit sync."}
                      </p>
                    </div>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <Button
                      type="button"
                      size="sm"
                      onClick={() => connectGitHubMutation.mutate()}
                      disabled={connectGitHubMutation.isPending}
                    >
                      {connectGitHubMutation.isPending ? (
                        <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                      ) : (
                        <Github className="mr-1.5 size-3.5" />
                      )}
                      {ghStatus?.is_connected ? "Reconnect GitHub" : "Connect GitHub"}
                    </Button>
                  </div>
                </div>
              )}

              {/* Connected Account Summary or Connect Prompt */}
              {ghStatus?.is_connected ? (
                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-background p-3.5">
                    <div className="flex items-center gap-3 min-w-0">
                      {ghStatus.account_avatar_url ? (
                        <img
                          src={ghStatus.account_avatar_url}
                          alt={ghStatus.github_username || "GitHub account"}
                          className="size-9 rounded-full border border-border object-cover shrink-0"
                        />
                      ) : (
                        <div className="flex size-9 items-center justify-center rounded-full bg-primary/10 text-primary shrink-0">
                          <Github className="size-4" />
                        </div>
                      )}
                      <div className="min-w-0 space-y-0.5">
                        <div className="flex items-center gap-2">
                          <p className="text-sm font-semibold text-foreground truncate">
                            @{ghStatus.github_username || "github-account"}
                          </p>
                          {ghStatus.account_type && (
                            <Badge variant="secondary" className="text-[10px]">
                              {ghStatus.account_type}
                            </Badge>
                          )}
                        </div>
                        <p className="text-[11px] text-muted-foreground">
                          {ghStatus.auth_type === "github_app"
                            ? ghStatus.repository_selection === "all"
                              ? "Installed for all repositories"
                              : `Installed for ${ghStatus.authorized_repos_count} selected repositor${ghStatus.authorized_repos_count === 1 ? "y" : "ies"}`
                            : `Connected via ${ghStatus.auth_type?.toUpperCase() || "OAuth"}`}
                        </p>
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      {ghStatus.auth_type === "github_app" && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          onClick={() => syncGitHubMutation.mutate()}
                          disabled={syncGitHubMutation.isPending}
                        >
                          <RefreshCw
                            className={cn(
                              "mr-1.5 size-3.5",
                              syncGitHubMutation.isPending && "animate-spin",
                            )}
                          />
                          Sync
                        </Button>
                      )}
                      {ghStatus.manage_installation_url && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          asChild
                        >
                          <a
                            href={ghStatus.manage_installation_url}
                            target="_blank"
                            rel="noreferrer"
                          >
                            <Settings2 className="mr-1.5 size-3.5" />
                            Manage Installation
                            <ExternalLink className="ml-1 size-3 opacity-70" />
                          </a>
                        </Button>
                      )}
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="text-destructive hover:text-destructive"
                        onClick={() => setDisconnectGitHubOpen(true)}
                        disabled={disconnectGitHubMutation.isPending}
                      >
                        <Unplug className="mr-1.5 size-3.5" />
                        Disconnect
                      </Button>
                    </div>
                  </div>

                  {/* Sync Status & Metadata */}
                  <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
                    <div className="rounded-lg border border-border bg-muted/20 p-2.5">
                      <p className="text-[10px] uppercase tracking-wider text-muted-foreground">
                        Repository Access
                      </p>
                      <p className="mt-0.5 text-xs font-semibold text-foreground">
                        {ghStatus.repository_selection === "all"
                          ? "All Repositories"
                          : "Selected Repositories"}
                      </p>
                    </div>
                    <div className="rounded-lg border border-border bg-muted/20 p-2.5">
                      <p className="text-[10px] uppercase tracking-wider text-muted-foreground">
                        Sync Status
                      </p>
                      <p className="mt-0.5 text-xs font-semibold text-emerald-600 dark:text-emerald-400">
                        {syncGitHubMutation.isPending
                          ? "Synchronizing..."
                          : "Synchronized"}
                      </p>
                    </div>
                    <div className="rounded-lg border border-border bg-muted/20 p-2.5">
                      <p className="text-[10px] uppercase tracking-wider text-muted-foreground">
                        Last Successful Sync
                      </p>
                      <p className="mt-0.5 text-xs font-semibold text-foreground">
                        {ghStatus.last_synced_at
                          ? formatRelativeTime(ghStatus.last_synced_at)
                          : ghStatus.connected_at
                            ? formatRelativeTime(ghStatus.connected_at)
                            : "Just now"}
                      </p>
                    </div>
                  </div>

                  {/* Authorized Repositories List */}
                  <div className="space-y-2.5 rounded-lg border border-border p-3.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5">
                        <FolderGit2 className="size-3.5 text-primary" />
                        <span className="text-xs font-semibold text-foreground">
                          Authorized Repositories ({authorizedRepos.length})
                        </span>
                      </div>
                      {authorizedRepos.length > 4 && (
                        <div className="relative w-48">
                          <Search className="pointer-events-none absolute left-2 top-2 size-3 text-muted-foreground" />
                          <Input
                            value={repoSearch}
                            onChange={(e) => setRepoSearch(e.target.value)}
                            placeholder="Filter repositories..."
                            className="h-7 pl-6 text-xs"
                          />
                        </div>
                      )}
                    </div>

                    {authorizedRepos.length === 0 ? (
                      <p className="text-xs text-muted-foreground py-2">
                        No repositories found in this installation yet. Click{" "}
                        <span className="font-medium text-foreground">
                          Manage Installation
                        </span>{" "}
                        to grant repository access, then click{" "}
                        <span className="font-medium text-foreground">
                          Sync
                        </span>
                        .
                      </p>
                    ) : filteredAuthorizedRepos.length === 0 ? (
                      <p className="text-xs text-muted-foreground py-2">
                        No authorized repositories match &ldquo;{repoSearch}&rdquo;.
                      </p>
                    ) : (
                      <div className="max-h-56 space-y-1.5 overflow-y-auto pr-1">
                        {filteredAuthorizedRepos.map((repo) => (
                          <div
                            key={repo.id}
                            className="flex items-center justify-between gap-2 rounded-md border border-border/70 bg-background px-2.5 py-2 text-xs"
                          >
                            <div className="flex items-center gap-2 min-w-0">
                              {repo.is_private ? (
                                <Lock className="size-3.5 shrink-0 text-amber-500" />
                              ) : (
                                <Globe className="size-3.5 shrink-0 text-emerald-500" />
                              )}
                              <span className="font-mono font-medium text-foreground truncate">
                                {repo.full_name}
                              </span>
                            </div>
                            <div className="flex items-center gap-2 shrink-0">
                              <Badge
                                variant="outline"
                                className="text-[10px] font-mono"
                              >
                                {repo.default_branch}
                              </Badge>
                              <Badge
                                variant="secondary"
                                className="text-[10px]"
                              >
                                {repo.is_private ? "Private" : "Public"}
                              </Badge>
                              <a
                                href={repo.html_url}
                                target="_blank"
                                rel="noreferrer"
                                className="text-muted-foreground hover:text-foreground"
                                title="Open on GitHub"
                              >
                                <ExternalLink className="size-3.5" />
                              </a>
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              ) : (
                <div className="flex flex-col gap-3 rounded-lg border border-border bg-muted/20 p-4">
                  <div className="space-y-1">
                    <p className="text-xs font-semibold text-foreground">
                      Connect your GitHub account or organization
                    </p>
                    <p className="text-xs text-muted-foreground leading-relaxed">
                      Authorize RepoMind via the official GitHub App to access
                      private repositories, paginate full commit history, and
                      inspect code diffs without manual access tokens.
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      type="button"
                      size="sm"
                      onClick={() => connectGitHubMutation.mutate()}
                      disabled={
                        connectGitHubMutation.isPending ||
                        completeAppCallbackMutation.isPending
                      }
                    >
                      {connectGitHubMutation.isPending ? (
                        <Loader2 className="mr-1.5 size-3.5 animate-spin" />
                      ) : (
                        <Github className="mr-1.5 size-3.5" />
                      )}
                      Connect GitHub
                    </Button>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>

          {/* Quota & Usage Summary */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <FolderGit2 className="size-4 text-primary" />
                Quota &amp; Usage Summary
              </CardTitle>
              <CardDescription>
                Live repository, storage, and monthly ingestion usage for{" "}
                {usageQuery.data?.period_month || "current period"}
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-3">
              {usageQuery.isLoading ? (
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Loader2 className="size-3.5 animate-spin" />
                  Loading usage summary...
                </div>
              ) : usageQuery.data ? (
                <div className="grid gap-3 sm:grid-cols-3">
                  <div className="rounded-lg border border-border bg-muted/20 p-3">
                    <p className="text-xs text-muted-foreground">Repositories</p>
                    <p className="mt-1 text-sm font-semibold text-foreground">
                      {usageQuery.data.usage.repository_count} /{" "}
                      {usageQuery.data.limits.max_repositories}
                    </p>
                    <p className="mt-0.5 text-[11px] text-muted-foreground">
                      Remaining: {usageQuery.data.remaining.repositories}
                    </p>
                  </div>
                  <div className="rounded-lg border border-border bg-muted/20 p-3">
                    <div className="flex items-center justify-between">
                      <p className="text-xs text-muted-foreground">Storage</p>
                      {typeof usageQuery.data.usage.storage_usage_percent === "number" && (
                        <span className="text-[11px] font-medium text-muted-foreground tabular-nums">
                          {usageQuery.data.usage.storage_usage_percent}%
                        </span>
                      )}
                    </div>
                    <p className="mt-1 text-sm font-semibold text-foreground">
                      {formatBytes(usageQuery.data.usage.stored_bytes)} /{" "}
                      {formatBytes(
                        usageQuery.data.limits.allocated_storage_bytes ??
                          usageQuery.data.limits.max_storage_bytes
                      )}
                    </p>
                    <p className="mt-0.5 text-[11px] text-muted-foreground">
                      Remaining:{" "}
                      {formatBytes(usageQuery.data.remaining.storage_bytes)}
                      {usageQuery.data.usage.storage_limit_reached ? " · Limit reached" : ""}
                    </p>
                  </div>
                  <div className="rounded-lg border border-border bg-muted/20 p-3">
                    <p className="text-xs text-muted-foreground">
                      Monthly Ingestions
                    </p>
                    <p className="mt-1 text-sm font-semibold text-foreground">
                      {usageQuery.data.usage.ingestion_operations} /{" "}
                      {usageQuery.data.limits.max_monthly_ingestions}
                    </p>
                    <p className="mt-0.5 text-[11px] text-muted-foreground">
                      Remaining:{" "}
                      {usageQuery.data.remaining.monthly_ingestions} (
                      {usageQuery.data.usage.successful_ingestions} ok,{" "}
                      {usageQuery.data.usage.failed_ingestions} failed)
                    </p>
                  </div>
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Usage summary is unavailable right now.
                </p>
              )}
              {usageQuery.data &&
                (usageQuery.data.remaining.repositories === 0 ||
                  usageQuery.data.remaining.storage_bytes === 0 ||
                  usageQuery.data.remaining.monthly_ingestions === 0) && (
                  <p className="text-xs text-destructive">
                    One or more account quotas have been reached. Delete unused
                    repositories or wait for the next monthly period.
                  </p>
                )}
            </CardContent>
          </Card>

          {/* Repository Defaults */}
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <GitBranch className="size-4 text-primary" />
                Repository Preferences
              </CardTitle>
              <CardDescription>
                Default branch and analysis behavior for newly added
                repositories
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="pref-branch">Default Branch</Label>
                <Select
                  value={settings.preferences.defaultBranch}
                  onValueChange={(val) =>
                    updatePreferences({ defaultBranch: val })
                  }
                >
                  <SelectTrigger id="pref-branch">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="main">main</SelectItem>
                    <SelectItem value="master">master</SelectItem>
                    <SelectItem value="develop">develop</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className="flex items-center justify-between rounded-lg border border-border px-3.5 py-2.5">
                <div>
                  <p className="text-xs font-medium text-foreground">
                    Auto-analyze on repository connect
                  </p>
                  <p className="text-[11px] text-muted-foreground">
                    Begin indexing immediately after GitHub URL or ZIP
                    submission
                  </p>
                </div>
                <Switch
                  checked={settings.preferences.autoAnalyzeOnConnect}
                  onCheckedChange={(val) =>
                    updatePreferences({ autoAnalyzeOnConnect: val })
                  }
                />
              </div>

              <div className="flex items-center justify-between rounded-lg border border-border px-3.5 py-2.5">
                <div>
                  <p className="text-xs font-medium text-foreground">
                    Include external devDependencies
                  </p>
                  <p className="text-[11px] text-muted-foreground">
                    Surface build tooling packages inside dependency summaries
                  </p>
                </div>
                <Switch
                  checked={settings.preferences.includeDevDependencies}
                  onCheckedChange={(val) =>
                    updatePreferences({ includeDevDependencies: val })
                  }
                />
              </div>
            </CardContent>
          </Card>
        </div>
      </div>

      <ConfirmDialog
        open={disconnectGitHubOpen}
        onOpenChange={setDisconnectGitHubOpen}
        title="Disconnect GitHub integration?"
        description="RepoMind will remove your stored GitHub App credentials and authorized repository list. Private repository synchronization will stop until you reconnect."
        confirmLabel="Disconnect GitHub"
        onConfirm={() => {
          setDisconnectGitHubOpen(false);
          disconnectGitHubMutation.mutate();
        }}
      />

      <ConfirmDialog
        open={deleteAccountOpen}
        onOpenChange={setDeleteAccountOpen}
        title="Delete your RepoMind account?"
        description="This permanently deletes your account, connected repositories, and analysis history. This action cannot be undone."
        confirmLabel="Delete Account"
        onConfirm={() => {
          setDeleteAccountOpen(false);
          deleteAccountMutation.mutate();
        }}
      />
    </div>
  );
}
