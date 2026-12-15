# Recipe to Shopping List

Open **Recipes** in the sidebar, type a RecipeTin Eats recipe name (or paste a
link), pick the right match, untick what you already have, and press
**Add ticked to shopping list**. Nothing is added before you press it.

## Options

- **todo_entity**: the to-do list to add to. The built-in Shopping List is
  `todo.shopping_list`; any to-do list works.
- **include_quantities**: on adds "White mushrooms (400 g)", off adds "White mushrooms".

Pantry staples you tell it to remember are kept in the add-on's own storage, so
they survive updates. No token is needed: the add-on talks to Home Assistant
through the Supervisor.
