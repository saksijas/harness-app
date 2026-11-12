// repolish Task 21
import { PermissionGrants } from "../../components/PermissionGrants"; // yolo mode
// repolish Task 23
import { PresetPicker } from "../../components/PresetPicker";
import { useGrants } from "../../components/PermissionGrants";
// end repolish Task 23

export function Permissions() {
  // repolish Task 23: a preset picker per repo, today's grants under "Customize by role".
  const grants = useGrants();
  return (
    <>
      {grants.data && (
        <section className="card" aria-labelledby="presets-heading">
          <h2 id="presets-heading">Permission presets</h2>
          {(grants.data.repos ?? []).map((r) => (
            <PresetPicker key={r} repo={r} />
          ))}
        </section>
      )}
      <details className="customize-grants">
        <summary>Customize by role</summary>
        <PermissionGrants />
      </details>
    </>
  );
  // end repolish Task 23
}
// end repolish Task 21
