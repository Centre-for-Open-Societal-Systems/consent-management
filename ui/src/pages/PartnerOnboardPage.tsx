import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, ApiError } from "../api/client";
import type { PartnerCreate } from "../api/types";

const EMPTY: PartnerCreate = {
  partner_mgmt_id: "",
  audience: "",
  controller_id: "",
  name: "",
};

export default function PartnerOnboardPage() {
  // ?audience=…&partner_mgmt_id=…&name=… — adding another controller binding
  // for a partner that already has one.
  const [params] = useSearchParams();
  const existingAudience = params.get("audience") || "";
  const existingPmId = params.get("partner_mgmt_id") || "";
  const [form, setForm] = useState<PartnerCreate>({
    ...EMPTY,
    audience: existingAudience,
    partner_mgmt_id: existingPmId,
    name: params.get("name") || "",
  });
  const [touched, setTouched] = useState(false);
  const navigate = useNavigate();
  const qc = useQueryClient();
  // Controllers are an open set (any registry); offer the ones already bound.
  const meta = useQuery({ queryKey: ["meta"], queryFn: () => api.getMeta() });

  const create = useMutation({
    mutationFn: () =>
      api.createPartner({
        audience: form.audience.trim(),
        controller_id: form.controller_id.trim(),
        partner_mgmt_id: form.partner_mgmt_id?.trim() || null,
        name: form.name?.trim() || null,
      }),
    onSuccess: (partner) => {
      qc.invalidateQueries({ queryKey: ["partners"] });
      navigate(`/partners/${partner.id}`);
    },
  });

  const set = (k: keyof PartnerCreate) => (e: React.ChangeEvent<HTMLInputElement>) =>
    setForm((f) => ({ ...f, [k]: e.target.value }));

  // A new partner must name its Partner-Management partner; a field of only
  // spaces counts as empty. Adding a controller to an existing partner may leave
  // it blank: the server then uses the partner's existing reference.
  const errors = {
    partner_mgmt_id:
      !existingAudience && !form.partner_mgmt_id?.trim() ? "Enter the Partner Management ID." : null,
    audience: !form.audience.trim() ? "Enter the audience." : null,
    controller_id: !form.controller_id.trim() ? "Enter the controller ID." : null,
  };
  const valid = !errors.partner_mgmt_id && !errors.audience && !errors.controller_id;
  const show = (k: keyof typeof errors) =>
    touched && errors[k] ? (
      <div className="field-error" id={`binding-${k}-error`} role="alert">
        {errors[k]}
      </div>
    ) : null;

  return (
    <div>
      <div className="spread">
        <h1>{existingAudience ? "Add controller binding" : "New binding"}</h1>
        <Link to="/partners" className="btn-secondary">
          Cancel
        </Link>
      </div>

      {existingAudience && (
        <div className="notice notice-info">
          Adding a binding for partner <code className="mono">{existingAudience}</code> to another
          controller. It gets its own policy; the partner's other bindings are unchanged.
        </div>
      )}

      <div className="notice notice-info">
        A binding links a <strong>Partner-Management partner</strong> to a controller. Partner
        identity, keys and onboarding are managed in Partner Management — here you only bind that
        partner to a controller and (next) define its data-share policy.
      </div>

      <form
        className="card"
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          setTouched(true);
          if (valid) create.mutate();
        }}
      >
        <div className="field">
          <label htmlFor="binding-partner-mgmt-id">
            Partner Management ID{existingAudience ? "" : " *"}
          </label>
          <input
            id="binding-partner-mgmt-id"
            type="text"
            value={form.partner_mgmt_id ?? ""}
            onChange={set("partner_mgmt_id")}
            placeholder="PARTNER_ACME"
            disabled={!!existingAudience && !!existingPmId}
            required={!existingAudience}
            aria-invalid={touched && !!errors.partner_mgmt_id}
            aria-describedby={touched && errors.partner_mgmt_id ? "binding-partner_mgmt_id-error" : undefined}
          />
          {show("partner_mgmt_id")}
          <div className="hint">
            The partner's reference in Partner Management, used to fetch its signing keys to verify
            consent objects.
          </div>
        </div>

        <div className="field">
          <label htmlFor="binding-audience">Audience *</label>
          <input
            id="binding-audience"
            type="text"
            value={form.audience}
            onChange={set("audience")}
            placeholder="https://registry.example.org"
            disabled={!!existingAudience}
            required
            aria-invalid={touched && !!errors.audience}
          />
          {show("audience")}
          <div className="hint">
            Expected <code className="mono">aud</code> claim in the partner's signed consent
            objects. Validation rejects mismatches.
          </div>
        </div>

        <div className="field">
          <label htmlFor="binding-controller-id">Controller ID *</label>
          <input
            id="binding-controller-id"
            type="text"
            list="known-controller-ids"
            value={form.controller_id}
            onChange={set("controller_id")}
            placeholder="farmer-registry"
            required
            aria-invalid={touched && !!errors.controller_id}
          />
          {show("controller_id")}
          <datalist id="known-controller-ids">
            {(meta.data?.known_controller_ids ?? []).map((c) => (
              <option key={c} value={c} />
            ))}
          </datalist>
          <div className="hint">
            The registry (data controller) this binding is for. One Consent Manager serves several
            controllers; the same partner may be bound to more than one. Pick a controller already
            in use or type a new one.
          </div>
        </div>

        <div className="field">
          <label>Label (optional)</label>
          <input type="text" value={form.name ?? ""} onChange={set("name")} placeholder="Acme Lending" />
          <div className="hint">Display label only — authoritative identity lives in Partner Management.</div>
        </div>

        {create.error && (
          <div className="notice notice-error">
            {create.error instanceof ApiError ? create.error.message : "Failed to create binding."}
          </div>
        )}

        <div className="row">
          <button type="submit" className="btn-primary" disabled={create.isPending}>
            {create.isPending ? "Creating…" : "Create binding"}
          </button>
        </div>
      </form>
    </div>
  );
}
