// The island asks the Project form for things with DOM events that leave the shadow root.
export function create_host_events(element) {
	return (name, detail) =>
		element.value?.dispatchEvent(new CustomEvent(name, { bubbles: true, composed: true, detail }));
}
