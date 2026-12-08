import { ChangePasswordForm } from "./change-password-form";

export default function SecuritySettingsPage() {
  return (
    <div className="mx-auto max-w-md space-y-6">
      <div>
        <h1 className="text-2xl font-semibold">Security</h1>
        <p className="text-muted-foreground mt-1 text-sm">
          Changing your password signs out every other device.
        </p>
      </div>
      <ChangePasswordForm />
    </div>
  );
}
