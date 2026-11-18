// 088 T10 (spec §6): whose slice the Asks tab shows. Another person's slice
// is read-only: it shows their asks and links, never a button.
export function CrewPersonPicker({
  people,
  person,
  onChange,
}: {
  people: string[];
  person: string;
  onChange: (person: string) => void;
}) {
  if (people.length < 2) return null;
  return (
    <div className="crew-person">
      <label htmlFor="crew-person">Whose asks</label>
      <select id="crew-person" value={person} onChange={(event) => onChange(event.target.value)}>
        {people.map((p) => (
          <option key={p} value={p}>
            {p}
          </option>
        ))}
      </select>
    </div>
  );
}
