"use client";

import { useEffect, useState } from "react";
import { useForm } from "react-hook-form";
import { Loader2, CheckCircle2, XCircle } from "lucide-react";

import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Checkbox } from "@/components/ui/checkbox";
import { Button } from "@/components/ui/button";
import { useAdminSettings } from "@/lib/use-admin-settings";
import { configurationApi } from "@/lib/configuration-api";
import { SettingsPageShell, Field, FieldGrid } from "@/components/admin/settings-page-shell";
import type { AdminPaymentConfig } from "@/types/configuration";

// The currencies the backend accepts for payments (SUPPORTED_CURRENCIES in
// backend/apps/configuration/models.py — all two-decimal currencies, which
// is what the paise conversion assumes). A free-text field here used to
// accept any three characters, including ones that would mis-scale a charge.
const CURRENCIES = ["INR", "USD", "EUR", "GBP", "AUD", "CAD"];

interface FormValues {
  razorpay_key_id: string;
  razorpay_key_secret: string;
  razorpay_webhook_secret: string;
  default_currency: string;
  mode: string;
  is_enabled: boolean;
}

export default function PaymentSettingsPage() {
  const { data, status, saving, saveError, saved, save, reload } = useAdminSettings(
    configurationApi.payment.get,
    configurationApi.payment.update
  );

  const { register, handleSubmit, reset } = useForm<FormValues>();
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<{ success: boolean; detail: string } | null>(null);

  useEffect(() => {
    if (data) {
      reset({
        razorpay_key_id: data.razorpay_key_id,
        razorpay_key_secret: "",
        razorpay_webhook_secret: "",
        default_currency: data.default_currency,
        mode: data.mode,
        is_enabled: data.is_enabled,
      });
    }
  }, [data, reset]);

  async function onSubmit(values: FormValues) {
    setTestResult(null);
    await save(values as Partial<AdminPaymentConfig>).catch(() => undefined);
  }

  async function handleTest() {
    setTesting(true);
    setTestResult(null);
    try {
      const result = await configurationApi.testPaymentConnection();
      setTestResult(result);
    } catch {
      setTestResult({ success: false, detail: "Test request failed." });
    } finally {
      setTesting(false);
    }
  }

  return (
    <SettingsPageShell
      title="Payment Settings"
      description="Razorpay credentials, mode and currency. These drive checkout for every project payment."
      status={status}
      saving={saving}
      saved={saved}
      saveError={saveError}
      onRetry={reload}
      onSubmit={handleSubmit(onSubmit)}
      extraActions={
        <Button type="button" variant="outline" onClick={handleTest} disabled={testing}>
          {testing && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
          Test Connection
        </Button>
      }
    >
      {testResult && (
        <div
          className={
            "flex items-center gap-2 rounded-md border px-3 py-2 text-sm " +
            (testResult.success
              ? "border-emerald-300 bg-emerald-50 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950 dark:text-emerald-300"
              : "border-destructive/30 bg-destructive/10 text-destructive")
          }
        >
          {testResult.success ? <CheckCircle2 className="h-4 w-4" /> : <XCircle className="h-4 w-4" />}
          {testResult.detail}
        </div>
      )}

      <div className="flex items-center gap-2 rounded-md border border-border bg-secondary/50 p-3">
        <Checkbox id="is_enabled" {...register("is_enabled")} />
        <label htmlFor="is_enabled" className="text-sm font-medium text-foreground">
          Enable payment gateway
        </label>
        <span className="ml-auto text-xs text-muted-foreground">
          Lets customers pay through Razorpay. To require payment before work starts, also turn on Payments in Feature Flags.
        </span>
      </div>

      <FieldGrid>
        <Field label="Key ID" htmlFor="razorpay_key_id">
          <Input id="razorpay_key_id" {...register("razorpay_key_id")} />
        </Field>
        <Field
          label="Mode"
          htmlFor="mode"
          hint="Sandbox needs a test key ID (rzp_test_…); Live needs a live key ID (rzp_live_…)."
        >
          <Select id="mode" {...register("mode")}>
            <option value="SANDBOX">Sandbox</option>
            <option value="LIVE">Live</option>
          </Select>
        </Field>
      </FieldGrid>

      <FieldGrid>
        <Field
          label="Key secret"
          htmlFor="razorpay_key_secret"
          hint={data?.razorpay_key_secret_is_set ? "Configured — leave blank to keep it." : "Not set."}
        >
          <Input id="razorpay_key_secret" type="password" placeholder="••••••••" {...register("razorpay_key_secret")} />
        </Field>
        <Field
          label="Webhook secret"
          htmlFor="razorpay_webhook_secret"
          hint={data?.razorpay_webhook_secret_is_set ? "Configured — leave blank to keep it." : "Not set."}
        >
          <Input id="razorpay_webhook_secret" type="password" placeholder="••••••••" {...register("razorpay_webhook_secret")} />
        </Field>
      </FieldGrid>

      <Field
        label="Currency"
        htmlFor="default_currency"
        hint="Package prices are quoted and charged in this currency. A project keeps the currency it was first priced in."
      >
        <Select id="default_currency" className="max-w-[8rem]" {...register("default_currency")}>
          {CURRENCIES.map((c) => (
            <option key={c} value={c}>{c}</option>
          ))}
        </Select>
      </Field>
    </SettingsPageShell>
  );
}