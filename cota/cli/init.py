"""Initialize a named project or copy the bundled examples."""
import os
import shutil

from cota.templates import TEMPLATE_IGNORE, bot_templates_dir


def init(args):
    if any(getattr(args, key, None) for key in ('directory', 'template', 'delegate')):
        from cota.authoring import init_project
        return init_project(args)

    project_dir = "cota_projects"
    src_dir = bot_templates_dir()

    if not os.path.exists(project_dir):
        os.makedirs(project_dir)
        print(f"Created directory: {project_dir}")
    else:
        print(f"Directory {project_dir} already exists.")

    catalog = os.path.join(src_dir, "README.md")
    target_catalog = os.path.join(project_dir, "README.md")
    if os.path.isfile(catalog) and not os.path.lexists(target_catalog):
        shutil.copy2(catalog, target_catalog)
    for item in sorted(os.listdir(src_dir)):
        if item.startswith('.'):
            continue

        src_item = os.path.join(src_dir, item)
        dst_item = os.path.join(project_dir, item)
        if not all(os.path.isfile(os.path.join(src_item, name))
                   for name in ("agent.yml", "endpoints.yml")):
            continue
        if os.path.lexists(dst_item):
            print(f"Skipped existing Bot: {item}")
            continue
        try:
            shutil.copytree(src_item, dst_item, ignore=TEMPLATE_IGNORE)
            print(f"Copied Bot: {item}")
        except Exception as e:
            print(f"Error copying {item}: {str(e)}")
    print(f"Project template created in: {os.path.abspath(project_dir)}")
