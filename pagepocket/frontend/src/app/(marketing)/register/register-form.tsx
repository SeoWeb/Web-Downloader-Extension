"use client";

import { useState } from "react";
import { useSearchParams } from "next/navigation";
import Link from "next/link";
import { useForm } from "react-hook-form";
import { z } from "zod";
import { zodResolver } from "@hookform/resolvers/zod";
import { Button, buttonVariants } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  GoogleButton,
  OAuthDivider,
} from "@/components/marketing/google-button";

const registerSchema = z
  .object({
    name: z.string().min(1, "Name is required"),
    email: z.string().email("Enter a valid email"),
    password: z.string().min(8, "Password must be at least 8 characters"),
    confirmPassword: z.string(),
  })
  .refine((data) => data.password === data.confirmPassword, {
    message: "Passwords don't match",
    path: ["confirmPassword"],
  });

type RegisterValues = z.infer<typeof registerSchema>;

/** Callback-reported Google outcomes (easier-auth D9) → form-banner text. */
const GOOGLE_ERRORS: Record<string, string> = {
  google: "Google sign-in failed. Please try again.",
  google_cancelled: "Google sign-in was cancelled.",
};

// New Google users match password-registration UX: straight to onboarding.
const GOOGLE_SIGN_UP_HREF = `/api/auth/google/start?redirect=${encodeURIComponent("/app/onboarding")}`;

function getPasswordStrength(password: string): {
  label: string;
  color: string;
} {
  if (password.length === 0) return { label: "", color: "" };
  if (password.length < 8)
    return { label: "Too short", color: "text-destructive" };
  const hasUpper = /[A-Z]/.test(password);
  const hasNumber = /[0-9]/.test(password);
  const hasSpecial = /[^A-Za-z0-9]/.test(password);
  const score = [hasUpper, hasNumber, hasSpecial].filter(Boolean).length;
  if (score === 0) return { label: "Weak", color: "text-destructive" };
  if (score <= 1) return { label: "Fair", color: "text-yellow-600" };
  if (score <= 2) return { label: "Good", color: "text-green-600" };
  return { label: "Strong", color: "text-green-700" };
}

export default function RegisterForm({
  googleEnabled,
}: {
  googleEnabled: boolean;
}) {
  const searchParams = useSearchParams();
  const [serverError, setServerError] = useState<string | null>(
    () => GOOGLE_ERRORS[searchParams.get("error") ?? ""] ?? null,
  );
  // Set after ANY 2xx: the outcome is deliberately identical for new and
  // already-registered emails (no enumeration).
  const [submittedEmail, setSubmittedEmail] = useState<string | null>(null);

  const {
    register,
    handleSubmit,
    watch,
    formState: { errors, isSubmitting },
  } = useForm<RegisterValues>({
    resolver: zodResolver(registerSchema),
  });

  const password = watch("password", "");
  const strength = getPasswordStrength(password);

  async function onSubmit(data: RegisterValues) {
    setServerError(null);
    try {
      const res = await fetch("/api/session/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: data.name,
          email: data.email,
          password: data.password,
        }),
      });

      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        setServerError(body.error ?? "Something went wrong");
        return;
      }

      setSubmittedEmail(data.email);
    } catch {
      setServerError("Network error — please try again");
    }
  }

  if (submittedEmail) {
    return (
      <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
        <div
          className="w-full max-w-sm space-y-4 text-center"
          data-testid="register-confirmation"
        >
          <h1 className="text-2xl font-semibold">Check your details</h1>
          <p className="text-muted-foreground text-sm">
            If this email is new, we&apos;ve created your account — sign in to
            continue.
          </p>
          <Link
            href={`/login?email=${encodeURIComponent(submittedEmail)}`}
            className={buttonVariants({ className: "w-full" })}
          >
            Sign in
          </Link>
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4">
      <div className="w-full max-w-sm space-y-6">
        <div className="text-center">
          <h1 className="text-2xl font-semibold">Create an account</h1>
          <p className="text-muted-foreground mt-2 text-sm">
            Start saving and organising web pages
          </p>
        </div>

        {googleEnabled && (
          <>
            <GoogleButton href={GOOGLE_SIGN_UP_HREF} />
            <OAuthDivider />
          </>
        )}

        <form onSubmit={handleSubmit(onSubmit)} className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="name">Name</Label>
            <Input id="name" placeholder="Jane Doe" {...register("name")} />
            {errors.name && (
              <p className="text-destructive text-sm">{errors.name.message}</p>
            )}
          </div>

          <div className="space-y-2">
            <Label htmlFor="email">Email</Label>
            <Input
              id="email"
              type="email"
              placeholder="you@example.com"
              {...register("email")}
            />
            {errors.email && (
              <p className="text-destructive text-sm">{errors.email.message}</p>
            )}
          </div>

          <div className="space-y-2">
            <Label htmlFor="password">Password</Label>
            <Input
              id="password"
              type="password"
              placeholder="••••••••"
              {...register("password")}
            />
            {password.length > 0 && (
              <p className={`text-xs ${strength.color}`}>
                Strength: {strength.label}
              </p>
            )}
            {errors.password && (
              <p className="text-destructive text-sm">
                {errors.password.message}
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
            {isSubmitting ? "Creating account..." : "Create account"}
          </Button>
        </form>

        <p className="text-muted-foreground text-center text-sm">
          Already have an account?{" "}
          <Link href="/login" className="text-primary hover:underline">
            Sign in
          </Link>
        </p>
      </div>
    </div>
  );
}
