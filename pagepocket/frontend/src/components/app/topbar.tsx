"use client";

import { Search, LogOut, User } from "lucide-react";
import { ThemeToggle } from "@/components/ui/theme-toggle";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useRouter, useSearchParams } from "next/navigation";
import { useQueryClient, useQuery } from "@tanstack/react-query";
import { clientApi } from "@/lib/client-api";
import { useQK } from "@/components/providers/query-provider";
import { useState, useEffect, useRef } from "react";

export function AppTopbar() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const qk = useQK();
  const searchParams = useSearchParams();
  const currentQ = searchParams.get("q") ?? "";

  const [searchValue, setSearchValue] = useState(currentQ);
  const [debouncedQ, setDebouncedQ] = useState("");
  const [showPreview, setShowPreview] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setSearchValue(currentQ);
  }, [currentQ]);

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedQ(searchValue), 250);
    return () => clearTimeout(timer);
  }, [searchValue]);

  const { data: previewData } = useQuery({
    queryKey: qk("search-preview", debouncedQ),
    queryFn: () => clientApi.search({ q: debouncedQ, page_size: 5 }),
    enabled: debouncedQ.length >= 3 && showPreview,
  });

  useEffect(() => {
    function handleMouseDown(e: MouseEvent) {
      if (
        containerRef.current &&
        !containerRef.current.contains(e.target as Node)
      ) {
        setShowPreview(false);
      }
    }
    document.addEventListener("mousedown", handleMouseDown);
    return () => document.removeEventListener("mousedown", handleMouseDown);
  }, []);

  async function handleLogout() {
    await fetch("/api/session", { method: "DELETE" });
    queryClient.clear();
    router.push("/");
  }

  return (
    <header className="border-border flex h-14 items-center justify-between border-b px-4">
      <div
        className="relative flex max-w-md items-center gap-2"
        ref={containerRef}
      >
        <Search className="text-muted-foreground size-4" />
        <form
          className="flex-1"
          onSubmit={(e) => {
            e.preventDefault();
            if (searchValue.trim()) {
              router.push(
                `/app/search?q=${encodeURIComponent(searchValue.trim())}`,
              );
              setShowPreview(false);
            }
          }}
        >
          <input
            name="q"
            type="search"
            value={searchValue}
            onChange={(e) => {
              setSearchValue(e.target.value);
              setShowPreview(true);
            }}
            onFocus={() => {
              if (searchValue.length >= 3) setShowPreview(true);
            }}
            onBlur={() => {
              setTimeout(() => setShowPreview(false), 150);
            }}
            placeholder="Search pages..."
            className="placeholder:text-muted-foreground w-full bg-transparent text-sm outline-none"
          />
        </form>
        {showPreview && previewData && previewData.results.length > 0 && (
          <div className="border-border bg-popover absolute top-full right-0 left-0 z-50 mt-1 overflow-hidden rounded-lg border shadow-lg">
            {previewData.results.map((result) => (
              <button
                key={result.page_id}
                className="hover:bg-accent flex w-full items-center gap-2 px-3 py-2 text-left text-sm"
                onMouseDown={(e) => {
                  e.preventDefault();
                  router.push(`/app/pages/${result.page_id}`);
                  setShowPreview(false);
                }}
              >
                <Search className="text-muted-foreground size-3 shrink-0" />
                <span className="truncate">{result.title}</span>
              </button>
            ))}
          </div>
        )}
      </div>
      <div className="flex items-center gap-2">
        <ThemeToggle />
        <DropdownMenu>
          <DropdownMenuTrigger
            className="hover:bg-muted hover:text-foreground dark:hover:bg-muted/50 inline-flex size-8 shrink-0 items-center justify-center rounded-lg"
            aria-label="User menu"
          >
            <User className="size-4" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem
              onClick={() => router.push("/app/settings/security")}
            >
              Security
            </DropdownMenuItem>
            <DropdownMenuItem onClick={handleLogout}>
              <LogOut className="mr-2 size-4" />
              Log out
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </header>
  );
}
