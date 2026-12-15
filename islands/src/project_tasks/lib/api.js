// Writes go through desk, which shows any error; the promise rejects so the edit is undone.
const desk = () => window.frappe;

export const set_task_value = (name, fieldname, value) =>
	desk().xcall("frappe.client.set_value", { doctype: "Task", name, fieldname, value });

// one at a time: parallel calls deadlock on the task's `_assign`
let assigning = Promise.resolve();

/** Adds and removes assignees after any change still saving; resolves to the task's assignees. */
export function change_assignees(task, add, remove) {
	const run = async () => {
		if (add.length) {
			await desk().xcall("frappe.desk.form.assign_to.add", {
				doctype: "Task",
				name: task.name,
				assign_to: add,
				description: task.subject,
			});
		}
		for (const user of remove) {
			await desk().xcall("frappe.desk.form.assign_to.remove", {
				doctype: "Task",
				name: task.name,
				assign_to: user,
			});
		}
		// who is assigned now: an earlier change in the queue may have been refused
		const { message } = await desk().db.get_value("Task", task.name, "_assign");
		return JSON.parse(message?._assign || "[]");
	};
	const result = assigning.catch(() => {}).then(run);
	assigning = result;
	return result;
}

// enabled desk users matching `text`
export const search_users = (text) =>
	desk().db.get_link_options("User", text, { user_type: "System User", enabled: 1 }, 20);

export function confirm(message) {
	return new Promise((resolve) =>
		desk().confirm(
			message,
			() => resolve(true),
			() => resolve(false)
		)
	);
}
