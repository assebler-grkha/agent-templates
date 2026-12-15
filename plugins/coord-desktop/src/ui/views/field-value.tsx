import { For, Show } from "solid-js";
import type { Item } from "../../view";

type Field = Item["fields"][number];
type Link = { id: string; text: string; available?: boolean };

export function FieldValue(props: { value: Field[1]; select: (id: string) => void }) {
  const links = () => (Array.isArray(props.value) ? props.value : []) as Link[];
  return <Show when={Array.isArray(props.value)} fallback={String(props.value)}>
    <For each={links()}>{link => link.available
      ? <button class="cd-link" onClick={() => props.select(link.id)}>{link.text}</button>
      : <div>{link.text}</div>}
    </For>
  </Show>;
}
