"use client";

import { useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { zodResolver } from "@hookform/resolvers/zod";
import { Button, buttonVariants } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { KeyRound } from "lucide-react";

const resetSchema = z
  .object({
    newPassword: z.string().min(8, "Password must be at least 8 characters"),
    confirmPassword: z.string(),
  })
  .refine((data) => data.newPassword === data.confirmPassword, {
    message: "Passwords don't match",
    path: ["confirmPassword"],
  });

type ResetValues = z.infer<typeof resetSchema>;

export default function ResetForm() {
  const searchParams = useSearchParams();
  const token = searchParams.get("token");
  const [serverError, setServerError] = useState<string | null>(null);
  const [resetComplete, setResetComplete] = useState(false);

  const {
    register,
    handleSubmit,
    formState: { errors, isSubmitting },
  } = useForm<ResetValues>({
    resolver: zodResolver(resetSchema),
  });

  async function onSubmit(data: ResetValues) {
    setServerError(null);
    try {
      const res = await fetch("/api/session/reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token,
          new_password: data.newPassword,
        }),
      });

      if (res.ok) {
        setResetComplete(true);
        return;
      }
      const body = await res.json().catch(() => ({}));
      setServerError(body.error ?? "This reset link is invalid or has expired");
    } catch {
      setServerError("Network error — please try again");
    }
  }

  if (resetComplete) {
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div
          className="w-full max-w-sm space-y-4 text-center"
          data-testid="reset-confirmation"
        >
          <div className="bg-muted mx-auto flex h-12 w-12 items-center justify-center rounded-full">
            <KeyRound className="text-muted-foreground size-6" />
          </div>
          <h1 className="text-2xl font-semibold">Password updated</h1>
          <p className="text-muted-foreground text-sm">
            Your password has been changed and other sessions have been signed
            out.
          </p>
          <Link
            href="/login"
            className={buttonVariants({ className: "w-full" })}
          >
            Sign in
          </Link>
        </div>
      </div>
    );
  }

  if (!token) {
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div className="w-full max-w-sm space-y-4 text-center">
          <h1 className="text-xl font-semibold">Invalid reset link</h1>
          <p className="text-muted-foreground text-sm">
            This link is missing its reset token. Request a new one and open the
            latest email.
          </p>
          <Link
            href="/forgot-password"
            className="text-primary text-sm hover:underline"
          >
            Request a new reset link
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
      <div className="w-full max-w-sm space-y-6">
        <div className="text-center">
          <h1 className="text-2xl font-semibold">Choose a new password</h1>
          <p className="text-muted-foreground mt-2 text-sm">
            Reset links are valid for 30 minutes and can be used once
          </p>
        </div>

        <form onSubmit={handleSubmit(onSubmit)} className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="newPassword">New password</Label>
            <Input
              id="newPassword"
              type="password"
              placeholder="••••••••"
              {...register("newPassword")}
            />
            {errors.newPassword && (
              <p className="text-destructive text-sm">
                {errors.newPassword.message}
              </p>
            )}
          </div>

          <div className="space-y-2">
            <Label htmlFor="confirmPassword">Confirm password</Label>
            <Input
              id="confirmPassword"
              type="password"
              placeholder="••••••••"
              {...register("confirmPassword")}
            />
            {errors.confirmPassword && (
              <p className="text-destructive text-sm">
                {errors.confirmPassword.message}
              </p>
            )}
          </div>

          {serverError && (
            <div className="text-destructive text-sm">
              <p>{serverError}</p>
            </div>
          )}

          <Button type="submit" className="w-full" disabled={isSubmitting}>
            {isSubmitting ? "Updating password..." : "Update password"}
          </Button>
        </form>

        <p className="text-muted-foreground text-center text-sm">
          Link expired?{" "}
          <Link
            href="/forgot-password"
            className="text-primary hover:underline"
          >
            Request a new one
          </Link>
        </p>
      </div>
    </div>
  );
}
